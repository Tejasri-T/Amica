# Implementation Plan — Amica Personalities ("Vibes") (v3 — Final Frozen Architecture)

> **Goal:** Let users choose how Amica behaves and communicates across six presets (`warm`, `tactical`, `calm`, `playful`, `professional`, `analytical`) without changing Amica's core identity, capabilities, tools, skills, memory privacy rules, or safety boundaries.
> **Scope:** Phase 1 delivers the 6 presets (`warm` default), database persistence, compact prompt integration with explicit precedence, thread-level temporary overrides, server-validated confirmation for permanent preference updates via chat, same-thread concurrency protection, memory-extraction alignment, authenticated REST/SSE endpoints, Settings → Personalization UI with response previews, and automated tests.

## 1. Architectural Principles & Non-Goals

1. **Personality ≠ Capabilities:**
   - Vibes are **not** separate LangGraph subagents and **not** skills in `backend/server/skills.py` (`SKILL_REGISTRY`, L56–L65).
   - `get_bound_tools()` (`backend/server/agent.py`, L83–L85), progressive skill activation (`activate_skill`), and deterministic post-turn guardrails (`verify_plan()`, `backend/server/agent.py`, L1226–L1281) remain identical across all vibes.
   - Vibe resolution is deterministic (from `UserPreference` + LangGraph thread state); never add an extra LLM call per request to infer personality or classify confirmations.
2. **Strict Precedence & Invariant Core Qualities:**
   - Core system rules (`UNTRUSTED CONTENT BOUNDARY`, `SCOPE & SAFETY`, `TASK & SCHEDULE RULES`, `MEMORY & PRIVACY RULES`, `OUTPUT & INTEGRITY CONSTRAINTS`) always outrank personality style instructions.
   - Personality instructions are stylistic preferences, never behavioral permissions: they must not alter safety classifications, confirmation gates, tool-selection policies, fabricate certainty, or suppress relevant warnings.
   - Urgent, medical, high-risk, sensitive health-log, and low-mood wellbeing situations always override `playful`, casual, or terse stylistic cues.
   - Core invariant qualities (reliable, honest, respectful, context-aware, helpful, accurate) remain constant across all presets.
3. **Version-Controlled Presets, DB-Stored Selection, Clean Memory Boundary:**
   - Preset definitions live in a version-controlled JSON config file (matching `backend/server/data/condition_rules.json` and `backend/server/data/regional_foods_in.json` — avoiding a new `pyyaml` dependency in `backend/requirements.txt`).
   - Only the user's selected `vibe` (and future extension JSON) is stored in PostgreSQL/SQLite.
   - Switching vibes never writes to `user_memories`, and `MEMORY_EXTRACTION_INSTRUCTIONS` explicitly excludes Amica vibe/mode preference statements so stale chat remarks cannot clash with Settings.

## 2. Phase 1 Milestones

### Milestone 1 — Version-Controlled Vibe Definitions (`backend/server/data/personalities.json` & `backend/server/personalities.py`)

**Files to create:**
- `backend/server/data/personalities.json`
- `backend/server/personalities.py`

**Design details:**

1. **`backend/server/data/personalities.json`:**
   Define the six presets under a top-level `"presets"` map plus `"default_vibe": "warm"` and a shared `"preview_scenario"` string (*"You have an important deadline tomorrow and haven't started."*). Each entry separates UI metadata from prompt behavior, and demonstrates genuinely different problem-solving approaches (not just vocabulary) in both `behavior` and `sample_response`:
   - `warm` *(default)*: friendly, empathetic, supportive, conversational; acknowledges feelings/pressure naturally, then helps organize the work; explains without condescension; encourages without excessive positivity.
   - `tactical`: direct, strategic, analytical, action-oriented; identifies the critical deliverable, risks, and bottlenecks first; creates an execution plan; challenges weak reasoning constructively; avoids unnecessary reassurance.
   - `calm`: patient, composed, reassuring; reduces overwhelm and breaks scattered thoughts into manageable steps; avoids unnecessary urgency; uses measured language.
   - `playful`: lighthearted, witty, expressive; uses light humor naturally while still producing a useful plan; recognizes when to stay serious (urgent, clinical, health, or emotionally sensitive topics).
   - `professional`: structured, precise, objective; gives a structured action plan with clear priorities; prioritizes accuracy; avoids unnecessary casual banter.
   - `analytical`: curious, intellectual, detail-oriented; examines constraints, dependencies, underlying mechanisms, and trade-offs; questions assumptions; prefers depth over brevity when appropriate.

   Each preset schema includes:
   - `id`: `"warm" | "tactical" | "calm" | "playful" | "professional" | "analytical"`
   - `label`, `tagline`, `description`, `icon_key`, `is_default`
   - `sample_response`: concise static example response to `preview_scenario` consistent with the preset's `behavior` definitions
   - `tone`: concise tone summary
   - `communication`: `{ "verbosity": "...", "structure": "..." }`
   - `behavior`: `list[str]` (non-empty, 4–5 concrete behavioral and interaction guidelines)
   - `boundaries`: `str` (short reminder not to alter tool/confirmation/safety behavior or fabricate certainty)

2. **`backend/server/personalities.py`:**
   - Pydantic v2 models:
     - `VibeId = Literal["warm", "tactical", "calm", "playful", "professional", "analytical"]`
     - `AllowedIconKey = Literal[...]` (explicit registry matching the HUD icons added to `frontend/src/icons.ts`)
     - `PersonalityCommunicationConfig(BaseModel)`
     - `PersonalityPreset(BaseModel)` (validates non-empty `behavior` list and valid `icon_key`)
     - `PersonalityConfig(BaseModel)` (model-level validator enforcing: exactly one `is_default=True` preset, that preset matches `default_vibe`, and every map key equals `preset.id`)
     - `PersonalityPreferences(BaseModel)` (`vibe: VibeId = "warm"`)
   - Cached loader (`@lru_cache`) reading `Path(__file__).resolve().parent / "data" / "personalities.json"` and validating at startup so corrupted config fails fast.
   - Public helpers:
     - `get_personality_presets() -> list[PersonalityPreset]`
     - `get_personality_preset(vibe: Optional[str]) -> PersonalityPreset` (logs `logger.warning(...)` and falls back safely to `"warm"` when an unknown/corrupted non-`None` value is encountered; strict `normalize_vibe(vibe)` raises `ValueError` for API/tool validation)
     - `render_personality_prompt_block(vibe: Optional[str], *, is_thread_override: bool = False) -> str` — kept compact: includes only selected personality, tone, communication preferences, concrete behavioral guidelines, and a 1-line reminder that core instructions take precedence (without repeating safety rules already in the core prompt).

### Milestone 2 — User Preferences Persistence (`backend/server/database.py`)

**Schema addition:**
Add `UserPreference(Base)` (`__tablename__ = "user_preferences"`), modeled alongside `UserHealthProfile` (`backend/server/database.py`, L278–L320):
- `id`: `Uuid(as_uuid=True)`, PK, default `uuid.uuid4`
- `user_id`: `String(120)`, `ForeignKey("users.id", ondelete="CASCADE")`, `nullable=False`, `unique=True`, `index=True`
- `vibe`: `String(40)`, `nullable=False`, `default="warm"`
- `extensions_json`: `Text`, `nullable=False`, `default="{}"` *(single lightweight JSON hook for Phase 2 interaction dimensions/custom vibes while the project uses `Base.metadata.create_all()`; note that `create_all()` creates missing tables but does not run `ALTER TABLE` migrations on existing tables, and Phase 2 must strictly schema-validate its contents before use)*
- `created_at`, `updated_at`: `DateTime` (`utcnow`)

**Database helper functions:**
- `get_user_preferences(user_id: str = "default_user") -> dict[str, Any]`:
  - Reads `UserPreference` for `scoped_user_id`; if no row exists yet, returns default `{"user_id": scoped_user_id, "vibe": "warm", "updated_at": None}` without mutating the DB on read.
  - If an unknown/corrupted vibe string is found in storage, logs a warning and falls back safely to `"warm"`.
- `upsert_user_preferences(user_id: str = "default_user", *, vibe: Optional[str] = None) -> dict[str, Any]`:
  - Validates `vibe` via `normalize_vibe()`, calls `_ensure_user_exists(session, scoped_user_id)`, creates or updates the row inside a transaction-safe upsert (catching `IntegrityError` on concurrent first-write races and retrying the update), and returns `row.to_dict()`.

### Milestone 3 — Prompt Precedence, Memory Alignment & Server-Validated Vibe Tools (`backend/server/agent.py`, `backend/server/skills.py`, `backend/server/memory_tools.py`)

1. **Audit and update `AMICA_SYSTEM_PROMPT_TEMPLATE` (`backend/server/agent.py`, L160–L385) and skill prompts:**
   - Neutralize line 160 from `"You are Amica, a warm, reliable, and concise AI personal life assistant... maintaining a natural, supportive tone."` to:
     `"You are Amica, a reliable, honest, and context-aware AI personal life assistant. Help users manage tasks and schedules, stay organized, and make everyday decisions."`
   - Audit the rest of `AMICA_SYSTEM_PROMPT_TEMPLATE` and skill prompts for implicit tone cues (e.g., hardcoded `"keep it concise"`, `"always reassure"`, `"stay friendly"`) that would silently undermine `tactical`, `professional`, or `analytical`.
   - Expand `INSTRUCTION PRECEDENCE` (L174–L179) concisely:
     - `PERSONALITY & COMMUNICATION STYLE` is a stylistic preference, not a behavioral permission. It never alters tool availability, skill activation, confirmation gates, memory/privacy rules, or safety boundaries, and never justifies fabricating certainty or suppressing relevant warnings.
     - Core system rules (`UNTRUSTED CONTENT BOUNDARY`, `SCOPE & SAFETY`, `TASK & SCHEDULE RULES`, `MEMORY & PRIVACY RULES`, `OUTPUT & INTEGRITY CONSTRAINTS`) always outrank personality cues—including urgent, medical, sensitive health-log, and low-mood wellbeing situations.
     - The active `PERSONALITY & COMMUNICATION STYLE` block overrides any conflicting *vibe, personality, or conversational tone* preference recalled from `user_memories`, while preserving orthogonal user preferences (such as formatting, bulleted study notes, units, or currency).
   - Keep the core prompt stable and inject the compact `{personality_block}` directly **after** `SCOPE & SAFETY` and **before** `TOOL & SKILL ORCHESTRATION`.

2. **Keep `build_system_prompt()` (`backend/server/agent.py`, L494–L526) backward-compatible:**
   - Add optional parameters: `vibe: Optional[str] = None, vibe_is_override: bool = False`.
   - Defaults cleanly to `"warm"` when omitted (preserving compatibility with `backend/tests/test_phase_a.py` and `backend/tests/test_phase_c4.py`).

3. **Thread-level state, explicit turn counter & deterministic confirmation classification (`AgentState`, `prepare_context()`, `agent_node()`):**
   - Extend `AgentState` (`backend/server/agent.py`, L102–L113) with:
     - `user_turn_id: int` (monotonically increasing counter, default `0`, incremented by `+1` once per new user message—decoupled from message-history length so future history trimming/summarization never breaks turn tracking)
     - `vibe_override: Optional[str]` (standard last-value semantics)
     - `pending_vibe_change: Optional[dict[str, Any]]` (shape: `{"proposed_vibe": VibeId, "proposed_turn_id": int, "status": "awaiting_confirmation" | "confirmed", "confirmed_turn_id": Optional[int]}`)
   - In `prepare_context()` (`backend/server/agent.py`, L561–L574):
     - Increment `next_turn_id = (state.get("user_turn_id") or 0) + 1` once per incoming user turn (guarded so retries of the same turn do not double-increment).
     - **Omit** `vibe_override` from the returned update dict (never resetting it to `None`), so an active override persists across turns in the same LangGraph `thread_id` checkpoint while new threads start with no override.
     - **Server-side confirmation gate on `pending_vibe_change`:** when `pending_vibe_change` is active (`status == "awaiting_confirmation"`):
       - If `next_turn_id != pending_vibe_change["proposed_turn_id"] + 1` (expired), clear to `None`.
       - Otherwise, deterministically classify the actual current user message (or an explicit frontend confirmation action payload if sent by quick-reply UI):
         - **Explicit permanent confirmation** (e.g., *"permanently"*, *"yes, permanently"*, *"make it my default"*, *"update my setting"*, or explicit UI action `confirm_permanent`) → update `pending_vibe_change` to `status="confirmed", confirmed_turn_id=next_turn_id`.
         - **Explicit chat-only confirmation** (e.g., *"just this chat"*, *"only this conversation"*, *"temporary"*, or UI action `confirm_thread_only`) → clear `pending_vibe_change` to `None` (allowing `set_conversation_vibe`).
         - **Explicit rejection, ambiguous reply (*"okay"*, *"sure"*), or unrelated message (*"Actually, help me plan my assignment"*)** → immediately clear `pending_vibe_change` to `None` so no preference change can occur.
   - Clearing an override explicitly writes `{"vibe_override": None}`.
   - In `agent_node()` (`backend/server/agent.py`, L577–L603):
     - Resolve `thread_override = state.get("vibe_override")`.
     - If set, use `thread_override` (`vibe_is_override=True`); otherwise load `get_user_preferences(user_id)["vibe"]` (`vibe_is_override=False`).

4. **Two separate vibe tools in `CORE_TOOLS` (`backend/server/skills.py`) with explicit docstrings:**
   - **`set_conversation_vibe(vibe: Optional[str])`** — Docstring explicitly states: *"Temporarily changes Amica's personality for the current conversation only. Never modifies the user's persistent default preference in Settings."*
     - Returns `Command(update={"vibe_override": ..., "pending_vibe_change": None, "messages": [...]})` (same pattern as `activate_skill` and `set_execution_plan`).
     - Passing a valid preset ID sets `vibe_override` for the active thread only, clears any pending default-change prompt, and leaves `user_preferences.vibe` untouched. Because `tool_executor` loops back to `agent_node`, the same-turn reply immediately reflects the new vibe.
     - Passing `None`, `"default"`, or `"reset"` explicitly writes `vibe_override=None` so the user's Settings default resumes.
   - **`update_default_vibe(vibe: VibeId, state: Annotated[dict, InjectedState])`** — Docstring explicitly states: *"Stages or completes a permanent change to the user's saved default personality preference. Never modifies persistent preferences without a server-validated user confirmation from the follow-up turn."*
     - Reads `pending = state.get("pending_vibe_change")` and `current_turn_id = state.get("user_turn_id")` directly from `InjectedState` (no model-controlled boolean).
     - **Validated confirmation path** (`pending` exists, `pending["status"] == "confirmed"`, `pending["proposed_vibe"] == vibe`, and `pending["confirmed_turn_id"] == current_turn_id`): calls `upsert_user_preferences(user_id, vibe=vibe)` and returns `Command(update={"vibe_override": None, "pending_vibe_change": None, "messages": [...]})` so the pending action is consumed once and the current thread immediately adopts the newly saved default while other threads' overrides remain untouched.
     - **Proposal path** (all other cases—no `pending`, unconfirmed, mismatched vibe, same-turn call, or expired): does **not** write to the DB; stages `pending_vibe_change = {"proposed_vibe": vibe, "proposed_turn_id": current_turn_id, "status": "awaiting_confirmation", "confirmed_turn_id": None}` and returns `{"status": "confirmation_required", "current_vibe": current, "proposed_vibe": vibe}` instructing Amica to ask whether the user wants the change permanently or only for this conversation.

5. **Four-way tool routing rules in `AMICA_SYSTEM_PROMPT_TEMPLATE`:**
   - **Explicitly scoped to this conversation/chat** (*"be tactical just for this chat"*, *"keep it calm for this conversation"*) → Call `set_conversation_vibe(vibe)` immediately; do **not** call `update_default_vibe` and do not ask for permission.
   - **Ambiguous or permanent-sounding** (*"switch to tactical"*, *"change my vibe to analytical"*, *"I want you to be calmer"*) → Call `update_default_vibe(vibe)` once to stage `pending_vibe_change`, then ask explicitly: *"Do you want me to change your vibe to `<Label>` permanently, or just for this chat?"*
   - **Explicit follow-up reply on the next turn:**
     - Permanent confirmed (*"permanently"*, *"yes, update my setting"*) → Call `update_default_vibe(vibe)` to consume the server-validated pending confirmation.
     - Chat-only confirmed (*"just for this chat"*) → Call `set_conversation_vibe(vibe)`.
     - Declined, ambiguous, or unrelated topic → Do not call either tool; `prepare_context()` clears `pending_vibe_change` automatically.
   - **Hypothetical or exploratory** (*"what would playful sound like?"*) → Call neither tool; respond in plain text.

6. **Memory extraction alignment (`backend/server/memory_tools.py`):**
   - Update `MEMORY_EXTRACTION_INSTRUCTIONS` to explicitly exclude Amica personality/vibe/mode selections and temporary tone requests (e.g., *"I like tactical responses"*, *"be playful"*, *"switch to calm"*) from communication-preference extraction.
   - Preserve extraction of orthogonal formatting, domain, and locale preferences (e.g., metric units, INR, bulleted study notes).

### Milestone 4 — Authenticated REST API, Thread Concurrency, Live SSE/Chat Sync & Proactive Briefing (`backend/server/main.py`)

1. **Preferences endpoints:**
   - `GET /preferences/personality`: resolves `user_id = Depends(get_current_user_id)` and returns `{ "vibe": current_vibe, "preview_scenario": ..., "presets": [...] }`.
   - `PUT /preferences/personality`: accepts `PersonalityPreferencesUpdateRequest(vibe: VibeId)` (`422` on invalid values), calls `upsert_user_preferences(user_id, vibe=request.vibe)`, and returns the updated `PersonalityPreferencesResponse`.
2. **Thread-level ownership, concurrency protection & live sync:**
   - Verify authenticated `user_id` owns `thread_id` (returning `404`/`403` otherwise) on `GET /chat/history/{thread_id}` and `PUT /chat/history/{thread_id}/vibe`.
   - **Same-thread request serialization:** guard graph invocation (`POST /chat` / SSE) and `PUT /chat/history/{thread_id}/vibe` with a per-`thread_id` `asyncio.Lock` registry so simultaneous requests on the same thread cannot overwrite checkpoint state, lose overrides, or double-consume a pending confirmation.
   - Return `saved_vibe`, `vibe_override` (nullable), and `effective_vibe` (`vibe_override or saved_vibe`) in `GET /chat/history/{thread_id}`, `POST /chat`, and the final SSE metadata event emitted **after** tool execution and final state resolution finish.
   - `PUT /chat/history/{thread_id}/vibe` sets or clears (`None`) a thread override directly from the UI (also clearing any `pending_vibe_change`).
3. **Proactive Briefing alignment (`_generate_llm_briefing()` L482–L566 & `get_briefing()` L1000–L1053):**
   - Read `vibe = get_user_preferences(user_id)["vibe"]` (general proactive briefings outside an active conversation always use the saved default vibe, never a temporary thread override).
   - Key `_briefing_cache` on `(user_id, signal_fingerprint, memory_hash, vibe)` so changing personality produces a fresh briefing tone without stale cache bleed.
   - Inject `render_personality_prompt_block(vibe)` into `_generate_llm_briefing` while keeping all deterministic signal selection, prioritization, factual calculations, and `<untrusted_user_data>` trust rules strictly personality-independent.

### Milestone 5 — Frontend Settings UI & Derived Effective State (`frontend/src/`)

1. **State & Derived Effective Vibe (`frontend/src/state.ts`):**
   - Add `VibeId = 'warm' | 'tactical' | 'calm' | 'playful' | 'professional' | 'analytical'`.
   - Add `PersonalityPreset` (`id`, `label`, `tagline`, `description`, `sample_response`, `icon_key`, `is_default`).
   - Keep saved default and thread override strictly separated:
     - `state.personality.vibe`: saved user default (`VibeId`)
     - `state.threadVibeOverride`: temporary override for the active thread (`VibeId | null`)
     - Derived helper (never stored as a third mutable value): `getEffectiveVibe = () => state.threadVibeOverride ?? state.personality.vibe`.
   - Updating `state.personality.vibe` in Settings must **not** clear an active `state.threadVibeOverride` (matching backend semantics).
2. **Settings → Personalization Card (`frontend/src/panels/settings.ts`, `frontend/src/icons.ts`, `frontend/src/style.css`):**
   - Add `renderPersonalityCard()` at the top of `renderSettingsPanel()` (L570):
     - Header: `Personalization · Amica's Personality` + active badge (`ACTIVE: WARM`).
     - Responsive 2×3 / 3×2 grid of selectable preset cards with cohesive HUD SVG icons (matching `AllowedIconKey` in `personalities.py`), `DEFAULT` badge on `warm`, active highlight border/glow, and concise tagline.
     - Compact **Response Preview** strip below the grid showing `previewScenario` and the selected preset's static `sample_response` (instant switching, zero live LLM calls).
     - Disabled **"Custom Personality"** row with `FUTURE FEATURE` badge.
     - Clicking a preset dispatches `PUT /preferences/personality` with busy-state protection, updates `state.personality.vibe` (preserving any active `threadVibeOverride`), shows confirmation feedback, and marks the briefing dirty for the next chat view.
   - Call `fetchPersonalityPreferences()` in `frontend/src/main.ts` (L61–L66) when entering Settings (and optionally at boot).
3. **Chat Panel Integration (`frontend/src/panels/chat.ts`):**
   - Unobtrusive header pill derived from `getEffectiveVibe()` and `state.threadVibeOverride`: shows the active vibe—or `OVERRIDE: TACTICAL ×` when `threadVibeOverride` is non-null, with one-click reset via `PUT /chat/history/{thread_id}/vibe`.
   - Sync `state.personality.vibe` (from `saved_vibe`) and `state.threadVibeOverride` (from `vibe_override`) on every `POST /chat` response / final SSE metadata event so tool-driven changes reflect live without refreshing.

### Milestone 6 — Verification & Automated Tests

**New backend test suite (`backend/tests/test_personality.py`):**

| Area | What to verify |
| --- | --- |
| **Preset config & startup validation** | All 6 presets + `sample_response` load cleanly; `warm` is default; `normalize_vibe()` rejects invalid IDs; `get_personality_preset()` logs a warning and falls back safely to `warm`; corrupted preset config (missing default, multiple defaults, key/id mismatch, empty `behavior`, unknown `icon_key`) fails validation at startup. |
| **DB CRUD & concurrency** | `get_user_preferences()` returns `warm` without mutating DB; `upsert_user_preferences()` isolates per `user_id` and handles concurrent first-write races cleanly; invalid stored vibe logs warning and falls back to `warm`. |
| **Prompt & tool invariance** | `build_system_prompt()` includes compact `PERSONALITY & COMMUNICATION STYLE` for all 6 presets, retains precedence/safety/untrusted-data rules, defaults to `warm` when omitted; `get_bound_tools()` is identical across all vibes. |
| **Memory & safety rules** | `MEMORY_EXTRACTION_INSTRUCTIONS` excludes vibe/mode statements while keeping orthogonal formatting preferences; `INSTRUCTION PRECEDENCE` narrows override to vibe/tone memories and prioritizes safety/wellbeing over `playful`/`tactical`. |
| **Thread overrides (checkpointed)** | Thread A switches to `tactical` and persists across real checkpointer save/reload; Thread B uses saved default (no leakage); Thread A resets to saved default; Settings change while Thread A has active override keeps Thread A's override active; new thread after default change uses new saved default. |
| **Server-validated permanent confirmation** | Turn 1 `update_default_vibe("tactical")` stages `pending_vibe_change` without mutating DB; same-turn retry refuses to mutate DB; unrelated reply (*"help me plan my assignment"*) or ambiguous reply (*"okay"*) clears `pending_vibe_change` with no permanent change; explicit permanent confirmation updates DB, clears current thread's `vibe_override` and `pending_vibe_change`, and preserves other threads' overrides; explicit chat-only confirmation sets only `vibe_override` and clears `pending_vibe_change`; repeated confirmation tool call cannot consume the pending action twice; confirmation after expiry (>1 turn) is rejected. |
| **Same-thread concurrency** | Simultaneous requests to the same `thread_id` are serialized via per-thread lock with no lost overrides, overwritten state, or double-consumed pending confirmations. |
| **REST, ownership & Briefing** | `GET/PUT /preferences/personality` (`200` / `422`); unauthorized user accessing another user's `thread_id` on history/vibe endpoints is rejected (`403`/`404`); `POST /chat` / SSE emits final resolved `saved_vibe`, `vibe_override`, and `effective_vibe`; `GET /briefing` passes identical signal payloads regardless of `vibe` and separates cache keys per `vibe`. |

**Regression checks:**
- Backend: `backend\myenv\Scripts\python.exe -m pytest backend\tests` (verifying `test_phase_a.py`, `test_phase_b.py`, `test_phase_c*.py`, `test_phase_d*.py`, `test_health_wellness.py`, `test_llm_router.py`, and `test_personality.py`).
- Frontend: `npm run build` and `npm test` in `frontend/`.
- Manual behavioral check: run the same 2–3 real-world prompts (e.g., deadline crunch, stressed wellbeing check-in, decision trade-off) across all six presets to verify distinct interaction behavior, not just rewording.

## 3. Phase 2 Roadmap (Deferred, Supported by `extensions_json`)

- **Independent Interaction Dimensions:** `verbosity` (`concise | balanced | thorough`), `initiative` (`reactive | proactive`), `encouragement` (`minimal | balanced | high`), `directness` (`gentle | candid | blunt`).
- **Custom Personalities:** Schema-validated dimension builder in Settings → Personalization rather than raw system-prompt textboxes, keeping safety, memory, and tool policies non-overridable.