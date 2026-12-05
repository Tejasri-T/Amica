# Amica Feature Expansion Analysis

*Generated from comprehensive codebase exploration of Phases A-D*

---

## 1. Project Understanding

### What Amica Is Today

Amica is a sophisticated **AI-powered personal life assistant** with a unified conversational interface backed by:

| Component | Technology | Key Capability |
|-----------|------------|----------------|
| **Conversational Core** | LangGraph (async StateGraph) | Streaming SSE, request idempotency, tool-calling agent |
| **Task Management** | SQLAlchemy + PostgreSQL | CRUD, dependencies, recurrence, conflict detection, anchored scheduling |
| **Long-term Memory** | UserMemory table (8 categories) | Explicit + auto-extracted (LangMem), privacy guardrails, confidence filtering |
| **Dynamic Skills** | Progressive registry (lifestyle, nutrition, planner) | On-demand tool binding, `activate_skill`/`set_execution_plan` via LangGraph Commands |
| **LLM Router** | Multi-provider (Google, Groq, OpenAI, Anthropic, OpenRouter) | Model roulette, priority/round-robin, cooldowns, health monitoring |
| **Proactive Briefings** | Deterministic signals + LLM summarization | Overdue/upcoming/overlaps/overload detection, memory-aware caching |
| **Verification Loops** | 0-LLM deterministic checks | Schedule conflicts, dependency ordering, allergen safety |
| **Frontend** | Frameworkless TypeScript (HUD-style) | Tabbed panels, preserved state, streaming chat, optimistic UI |

### Core Architecture Strengths
- **Deterministic-first design**: Proactive signals, verification, conflict detection use 0 LLM calls
- **Skill-based tool binding**: Only active skills' tools bound per turn — lean context
- **Atomic idempotency**: Request-level deduplication prevents duplicate mutations
- **Memory-aware caching**: Briefings cached by (signals + memory hash)
- **Multi-provider LLM routing**: Failover, round-robin/priority, cooldowns, health monitoring
- **Frontend preserves state**: Chat input, messages, scroll position survive tab switches

### Current Gaps & Constraints
1. **Single-worker in-memory caches** — idempotency & briefing caches not shared across workers or durable across restarts
2. **No real-time/background processing** — all analysis is request-driven; no scheduler, push notifications, or background agents
3. **Single-user hardcoded auth** — `get_current_user_id()` returns `"default_user"`; no multi-tenancy

---

## 2. Feature Expansion Categories

| Category | Focus | Example Opportunities |
|----------|-------|----------------------|
| **🧠 Intelligence & Reasoning** | Deeper understanding, planning, multi-step reasoning | Chain-of-thought, recursive planning, knowledge synthesis |
| **🔗 Integrations & Ecosystem** | External services, calendars, email, wearables, smart home | Google Calendar, Outlook, Strava, Home Assistant, Notion |
| **🎯 Proactive & Predictive** | Background agents, notifications, habit learning | Push briefings, predictive scheduling, anomaly detection |
| **👥 Collaboration & Sharing** | Multi-user, shared tasks, family/household modes | Household calendars, delegated tasks, shared grocery lists |
| **📊 Analytics & Insights** | Life dashboards, productivity trends, correlations | Velocity charts, sleep→productivity correlation, goal trajectories |
| **🎨 Interface & Modalities** | Voice, mobile, widgets, AR/VR, richer visualizations | Whisper/Piper voice, PWA, watch complications, AR overlays |
| **🛡️ Privacy, Security & Control** | Local-first, encryption, data portability, audit logs | E2E encryption, GDPR export, granular permissions |
| **🏗️ Platform & Extensibility** | Plugin system, API for developers, marketplace | WASM sandbox, skill manifests, community marketplace |

---

## 3. High-Value Additions (Implement Soon)

These leverage existing architecture, require minimal new infrastructure, and deliver immediate user value.

### 📅 Calendar & Email Integration
**Impact: High** | **Effort: Low** | **Deps: OAuth lib, CalDAV client**

Sync with Google Calendar, Outlook, Apple Calendar, and email providers. Amica already has task scheduling, conflict detection, and recurrence — calendar sync is the natural extension.

**Implementation:**
- Add `CalendarProvider` skill with `sync_calendar`, `create_event`, `list_events` tools
- OAuth2 flow in Settings panel; tokens stored in `user_memories` (encrypted)
- Bidirectional sync: external events → Amica tasks, Amica tasks → external calendar
- Leverage existing `check_conflicts` and `find_time_conflicts` for cross-source detection

**User Value:**
- "Schedule my dentist appointment for Thursday" → creates in Google Calendar
- Morning briefing includes external meetings automatically
- Conflict detection across all calendars
- Email-to-task: "Forward this email to Amica to create a task"

---

### 🔔 Smart Notifications & Reminders
**Impact: High** | **Effort: Low-Medium** | **Deps: Redis/APScheduler, Web Push API**

Transform proactive briefings from pull-based (user opens app) to push-based. Amica already computes signals deterministically — add a scheduler to act on them.

**Implementation:**
- Add APScheduler/Celery Beat for background jobs (runs `get_proactive_signals` every 15-30 min)
- Web Push API (VAPID) for browser notifications; fallback to in-app toast queue
- Notification preferences in `user_memories` (category: `preference`, keys: `notify_*`)
- Smart timing: respect `routine` memories (wake/sleep), `do_not_disturb` windows
- Deduplication: only notify on *new* `signal_fingerprint` changes

**User Value:**
- "You have a meeting in 15 minutes" (browser notification)
- "Your schedule is overloaded tomorrow — want me to reschedule?" (evening prompt)
- Habit reminders: "Time for your evening walk" (from `routine` memory)
- Deadline alerts: "Report due in 2 hours" (from task due_time)

---

### 📎 File & Document Intelligence (RAG)
**Impact: High** | **Effort: Medium** | **Deps: pgvector, embedding model, OCR**

Users share context via chat today. Enable uploading PDFs, images, spreadsheets — Amica extracts, indexes, and references them in conversations and task creation.

**Implementation:**
- Add `DocumentProcessor` skill: `upload_document`, `search_documents`, `extract_tasks_from_document`
- pgvector extension on existing PostgreSQL for embeddings (no new infra)
- Chunking + embedding via `text-embedding-3-small` or local `bge-small-en-v1.5`
- OCR for images/PDFs via `tesseract` or cloud Vision API (configurable)
- Auto-extract tasks/dates from documents: "Here's my syllabus" → creates semester tasks

**User Value:**
- Upload lease agreement → Amica extracts rent due dates, creates recurring tasks
- Photo of receipt → logs expense, suggests budget category
- "Find that clause about termination in my contract" → semantic search
- Meeting notes PDF → extracts action items, creates tasks with dependencies

---

### 🏠 Household / Family Mode
**Impact: High** | **Effort: Medium-High** | **Deps: Auth system, multi-user DB schema**

Extend the single-user architecture to support households: shared calendars, grocery lists, chore delegation, family memories.

**Implementation:**
- Add `household_id` to `tasks`, `user_memories`; create `household_members` table
- Replace hardcoded `get_current_user_id()` with JWT/session auth
- Memory scoping: `personal` vs `shared` (category prefix `household_`)
- Task assignment: `assigned_to_user_id`, `visible_to` (household/all)
- New skill: `household` with `delegate_task`, `shared_grocery_list`, `family_calendar`

**User Value:**
- "Add milk to our grocery list" → shared list visible to partner
- "Remind Sarah to pick up kids at 5" → delegated task with notification
- Shared meal planning: "What's for dinner?" considers both preferences/allergies
- Household briefing: "Family schedule for tomorrow" merges all calendars

---

### 🧮 Habit Tracking & Routine Optimization
**Impact: High** | **Effort: Medium** | **Deps: Habit model, streak logic, visualization**

Amica has `routine` memories and daily snapshots. Add first-class habit tracking with streaks, consistency scores, and AI coaching.

**Implementation:**
- New `Habit` model: `frequency`, `target_minutes`, `streak_count`, `best_streak`, `last_completed`
- `habit_tracker` skill: `log_habit`, `get_habit_stats`, `suggest_habit_adjustments`
- Integrate with `complete_task` — habits can be recurring tasks with special semantics
- Weekly review: LLM analyzes completion patterns, suggests adjustments
- Visualization: heatmap calendar (GitHub-style) in Schedule panel

**User Value:**
- "I want to meditate daily" → creates habit, tracks 14-day streak 🔥
- "Why am I missing workouts?" → Amica analyzes: "You skip Tuesdays (late meetings)"
- Habit stacking suggestions: "Add 5-min stretch after your morning coffee"
- Quarterly review: "You've meditated 78/90 days — 87% consistency"

---

## 4. Medium-Term Expansions (Require Architectural Prep)

### 🤖 Background Agent Workers
**Impact: Very High** | **Effort: High** | **Deps: Celery/Redis, event bus, LangGraph Platform**

Move from request-driven to event-driven. Background agents continuously monitor, plan, and act.

| Agent Type | Responsibility |
|------------|----------------|
| **Scheduler Agent** | Nightly re-optimization of week |
| **Health Agent** | Correlates sleep/activity/nutrition |
| **Research Agent** | "Find best vacuum under $300" |
| **Maintenance Agent** | Detects stale tasks, suggests cleanup |

**Killer Workflow:**
- Nightly: "I've rescheduled your overloaded Wednesday"
- Weekly: "Your sleep correlates with late caffeine — try 2pm cutoff"
- Monthly: "You've completed 85% of goals — here's next quarter's plan"

---

### 🗣️ Voice Interface & Mobile App
**Impact: High** | **Effort: High** | **Deps: STT/TTS, Capacitor, offline sync**

Voice is the natural modality for a personal assistant. Mobile enables always-available capture.

**Voice Architecture:**
- STT: Whisper.cpp (local) or OpenAI Whisper API
- TTS: Piper (local) or ElevenLabs/OpenAI TTS
- VAD (Voice Activity Detection) for hands-free wake word
- WebRTC for low-latency streaming audio
- Offline queue: record → sync when online

**Mobile Strategy:**
- Capacitor wrapper for iOS/Android (reuse TS frontend)
- Background sync for tasks/briefings
- Widgets: today's tasks, quick capture, habit streaks
- Shortcuts/Siri integration: "Hey Amica, add task..."
- Local-first: SQLite + sync engine (PowerSync/ElectricSQL)

---

### 📊 Life Analytics Dashboard
**Impact: High** | **Effort: Medium-High** | **Deps: Chart lib, aggregation pipeline**

Transform raw task/memory data into actionable insights.

**Visualizations:**
- Task completion velocity (burnup)
- Time allocation by category
- Habit consistency heatmaps
- Sleep/nutrition/productivity correlations
- Goal progress trajectories

**Insights Engine:**
- "You're 40% more productive on days with morning exercise"
- "Tasks estimated >2hrs take 2.3x longer — break them down"
- "Your weekend workload correlates with Monday stress"

---

### 🔌 Plugin System & Developer API
**Impact: Transformative** | **Effort: Very High** | **Deps: WASM sandbox, marketplace infra, permission model**

Open Amica to community skills: integrations, domain experts, custom workflows.

**Plugin Architecture:**
- WASM sandbox for safe user code (extism/wasmer)
- Plugin manifest: tools, permissions, triggers, UI components
- Hot-reload in development; signed packages for production
- Skill registry becomes plugin registry
- Community marketplace with ratings/reviews

**Example Plugins:**
- **Finance:** YNAB sync, investment tracking, tax estimates
- **Fitness:** Strava/Garmin import, workout planning
- **Learning:** Anki sync, spaced repetition scheduling
- **Travel:** Flight tracking, itinerary management
- **Smart Home:** Home Assistant, Hue, thermostat control

---

## 5. Long-Term Possibilities (Ambitious Evolution)

### 🧬 Digital Twin & Predictive Life Modeling
Build a continuously updated simulation of the user's life: schedules, energy, health, finances, relationships. Run "what-if" scenarios.

- **Core**: Unified state model (time, energy, resources, commitments) + Monte Carlo simulation
- **Data**: Calendar, wearables, financial accounts, communication patterns, self-reports
- **Outputs**: Optimal schedule recommendations, burnout risk predictions (2-week horizon), life decision support with confidence intervals

### 🌐 Ambient Computing & Spatial Integration
Amica moves beyond screens — present in AR glasses, smart home displays, car, watch. Context-aware, zero-friction.

- **Form factors**: AR glasses (contextual overlays), smart mirror (outfit+weather+schedule), car integration (commute briefing), kitchen display (meal plan)
- **Context awareness**: Location-aware ("At grocery store → show list"), activity detection ("Driving → read briefings aloud"), social context ("With family → hide work tasks")
- **Interaction**: Proactive glanceable info, micro-interactions (nod, glance, voice), anticipatory preparation

### 🤝 Multi-Agent Collaboration & Delegation
Amica as orchestrator of specialized sub-agents (research, coding, booking, negotiation) — and collaborates with other users' Amicas.

- **Internal swarm**: Research Agent, Booking Agent, Coding Agent, Negotiation Agent
- **Inter-Amica protocol**: "Amica, coordinate dinner with Sarah's Amica" → agents negotiate dietary prefs, calendars, venues → present options

---

## 6. Recommended Direction & Prioritization

### Strategic Priority Matrix

| Priority | Feature | Effort | Dependencies | Unlocks |
|----------|---------|--------|--------------|---------|
| **P0** | Calendar/Email Sync | Low | OAuth lib, CalDAV client | External schedule awareness |
| **P0** | Smart Notifications | Low-Med | Redis/APScheduler, Web Push | Proactive → Reactive shift |
| **P0** | Document Intelligence (RAG) | Medium | pgvector, embedding model | RAG, auto-task extraction |
| **P1** | Household/Family Mode | Medium-High | Auth system, multi-user DB | Shared life management |
| **P1** | Habit Tracking & Routines | Medium | Habit model, streak logic | Behavioral insights |
| **P1** | Background Agent Workers | High | Celery/Redis, event bus | Continuous intelligence |
| **P2** | Voice + Mobile (PWA) | High | STT/TTS, Capacitor, offline sync | Ambient accessibility |
| **P2** | Life Analytics Dashboard | Medium-High | Chart lib, aggregation pipeline | Quantified self insights |
| **P2** | Plugin System | Very High | WASM sandbox, marketplace infra | Ecosystem & extensibility |

---

### Recommended Next 3 Builds

1. **Calendar/Email Integration** — Highest user value per effort. Leverages existing conflict detection, recurrence, timezone handling. Start with Google Calendar (CalDAV) + Gmail API.

2. **Smart Push Notifications** — Transforms briefings from passive to active. Reuses `get_proactive_signals` deterministically. Add APScheduler + Web Push. 2-week sprint.

3. **Document Intelligence (RAG)** — Enables "upload syllabus → get semester plan". pgvector on existing Postgres. Start with PDF text extraction + embeddings.

---

### Architectural Investments to Make Now

1. **Auth System** — Replace hardcoded `user_id` with JWT/sessions. Enables household mode, multi-device, plugin permissions.

2. **Event Bus** — Add Redis Streams or Postgres `NOTIFY/LISTEN` for `task.created`, `memory.updated`, `briefing.generated`. Decouples background workers.

3. **Shared Cache Layer** — Move idempotency/briefing caches to Redis. Enables horizontal scaling, multi-worker deployments.

4. **Plugin SDK** — Define skill manifest schema, WASM interface, permission model. Start with internal plugins (calendar, habits) to dogfood.

---

### What Amica Could Become

| Timeline | Vision | Key Capabilities |
|----------|--------|------------------|
| **Year 1** | The Organized Self | All commitments in one place, never miss deadlines, documents auto-organized, habits tracked |
| **Year 2** | The Intelligent Household | Family coordination, voice-first mobile, analytics reveal patterns, plugins for finance/fitness/travel |
| **Year 3+** | The Life Co-Pilot | Predictive modeling (what-if), ambient presence (AR/car/home), agent swarm handles complex workflows, inter-agent coordination |

---

*This analysis is based on thorough exploration of the Amica codebase (Phases A-D complete). The architecture is well-positioned for these expansions — the deterministic-first design, skill-based tool binding, and memory-aware caching provide a strong foundation. The highest-impact near-term wins are **calendar sync**, **push notifications**, and **document intelligence**, all of which extend existing capabilities rather than requiring fundamental rewrites.*