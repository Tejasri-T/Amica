# Spec — Model Roulette & Multi-Key API Fallback

> Status: Frozen Specification (Ready for Implementation)  
> Related Backlog Item: [`todo.txt`](../todo.txt) (`make a roulette of models`)  
> Target Modules: `backend/server/llm_router/` (new 5-file package), `backend/server/agent.py`, `backend/server/memory_tools.py`, `backend/server/database.py`, `backend/server/main.py`, `frontend/src/panels/settings.ts` (Phase 2)

---

## 1. Goal & Motivation

Amica currently instantiates a single `ChatGoogleGenerativeAI` model configured with one `GOOGLE_API_KEY` and one `GEMINI_MODEL`. If that key hits a rate limit (`429` / quota exhausted) or that model/provider is temporarily busy (`503` / overloaded / timeout), chat turns, proactive briefings, and background memory extraction fail.

This specification defines a **Model Roulette & Multi-Key Fallback** subsystem that:
1. **Rotates API keys per provider** (and optional shared `quota_group`s) automatically when a key hits rate limits, quota exhaustion, or authentication failure.
2. **Falls back across AI models and providers** automatically when a model is busy, overloaded, timed out, or has no healthy keys remaining, while enforcing capability compatibility (`tools`, `structured_output`).
3. **Preserves Amica's existing architecture and test contracts** (`agent.get_base_llm()`, `agent.get_task_llm()`, `memory_tools.get_memory_llm()`, LangGraph `astream_events(..., version="v2")`, and LangMem `create_memory_manager`).

**Design Boundary:** The router only answers: (1) which configured candidate to try, (2) whether its key is healthy, (3) whether it satisfies required capabilities, (4) whether the call succeeded, and (5) which candidate to try next. It does **not** perform prompt-complexity routing or task-quality selection.

---

## 2. Scope & Phasing

- **Phase 1 (Core Backend Router & Env/File Config):**
  - Multi-key pool + optional `quota_group` + model cooldown tracking.
  - Multi-model/provider `priority` and `round_robin` roulette for Chat/Agent, Briefing, and Memory Extraction.
  - Provider-specific error classification, capability filtering, and total request deadline enforcement.
  - Configured via environment variables and/or `llm_roulette.json`, with internal `router.reload_config()`.
  - Read-only diagnostics endpoint (`GET /llm/status`, guarded by `Depends(get_current_user_id)`, no raw keys or key suffixes).
- **Phase 2 (Optional Runtime Management & Settings UI — Out of Scope for Phase 1):**
  - Runtime HTTP endpoints for adding/removing keys, reordering models, or manual reload/cooldown reset.
  - Settings panel card in [`frontend/src/panels/settings.ts`](../frontend/src/panels/settings.ts).
  - Explicitly excluded from Phase 1: DB persistence for keys, distributed health tracking, per-provider concurrency semaphores, dynamic model benchmarking, and prompt-complexity routing.

---

## 3. Current Integration Points in Amica

| Consumer | Entry Point | Invocation Pattern | Requirements |
| :--- | :--- | :--- | :--- |
| Main Chat & Streaming | [`agent.get_task_llm(tools)`](../backend/server/agent.py#L126-L129) -> [`get_base_llm()`](../backend/server/agent.py#L118-L123) | `llm.bind_tools(bound_tools).ainvoke(...)` and `graph.astream_events(..., version="v2")` | `requires_tools=True`, async streaming (`on_chat_model_stream`) |
| Proactive Briefing | [`main._generate_llm_briefing()`](../backend/server/main.py#L362-L403) -> `agent.get_base_llm()` | Unbound `asyncio.wait_for(llm.ainvoke(messages), timeout=15.0)` | JSON text output, `requires_tools=False` |
| Memory Extraction | [`memory_tools.get_memory_llm()`](../backend/server/memory_tools.py#L244-L249) | Passed into `langmem.create_memory_manager(..., schemas=[UserFact])` | `requires_structured_output=True`, `temperature=0` |

**Compatibility Invariant:** Existing tests in `backend/tests/test_phase_a.py`, `test_phase_b.py`, `test_phase_c3.py`–`test_phase_c5.py`, and `test_phase_d1.py` monkeypatch `agent.get_base_llm` and `agent.get_task_llm` (and expect `get_base_llm().bind_tools(...)`). Those function signatures and behaviors must remain intact.

---

## 4. High-Level Architecture & Module Structure

### 4.1 Compact 5-File Package (`backend/server/llm_router/`)

```text
backend/server/llm_router/
├── __init__.py      # Public exports: get_routed_chat_llm, get_routed_memory_llm, get_router_registry
├── config.py        # Env/JSON parsing, precedence, validation, optional quota_group
├── errors.py        # Provider-specific error classification -> normalized ErrorCategory
├── registry.py      # Health state (key/quota_group/model), cooldowns, capability-aware selection,
│                    # client cache with eviction, reload_config(), metrics & status snapshot
└── model.py         # RoutedChatModel(BaseChatModel): _agenerate, _astream, bind_tools,
                     # with_structured_output, deadline & attempt-budget loop
```

### 4.2 Why `RoutedChatModel(BaseChatModel)`?
1. **`astream_events(..., version="v2")` compatibility:** LangGraph emits `on_chat_model_stream` events specifically for `BaseChatModel` subclasses. Implementing `_astream` preserves [`stream_agent()`](../backend/server/agent.py#L1110-L1159) untouched.
2. **Per-candidate `bind_tools` and `with_structured_output`:** Calling `bind_tools(tools)` or `with_structured_output(...)` returns a lightweight bound proxy that sets capability requirements (`requires_tools=True` / `requires_structured_output=True`) and applies the binding to whichever concrete provider model is selected at call time.
3. **Full LangChain Delegation:** When delegating `_agenerate` and `_astream` to concrete provider models, `RoutedChatModel` must forward `run_manager`, callbacks, run configuration, metadata, and cancellation semantics so LangGraph tracing and streaming work identically to a direct model call.
4. **Mandatory Milestone 0 Spike:** Because LangChain's `BaseChatModel` internals vary by version, implementation **must** begin with a minimal compatibility PoC (Section 10) before building the full registry.

---

## 5. Configuration Specification

### 5.1 Precedence Order
1. Explicit JSON config file (`LLM_ROULETTE_CONFIG_PATH`, default `./llm_roulette.json` if present) or inline JSON env var (`LLM_ROULETTE_CONFIG`).
2. Multi-key + model list environment variables.
3. Legacy fallback: existing `GEMINI_MODEL` + `GOOGLE_API_KEY` (zero behavior change when roulette config is absent).

### 5.2 Environment Variables (Simple Setup)

```env
# Selection strategy: "priority" or "round_robin"
LLM_STRATEGY=priority

# Comma-separated ordered model candidates (format: provider:model)
LLM_CHAT_MODELS=google:gemini-2.5-flash,google:gemini-2.5-flash-lite,groq:llama-3.3-70b-versatile,openai:gpt-4o-mini
LLM_MEMORY_MODELS=google:gemini-2.5-flash-lite,groq:llama-3.3-70b-versatile,openai:gpt-4o-mini

# Per-provider comma-separated API keys (also reads legacy single-key vars as fallback)
GOOGLE_API_KEYS=AIzaKey1,AIzaKey2,AIzaKey3
GROQ_API_KEYS=gsk_Key1,gsk_Key2
OPENAI_API_KEYS=sk-Key1,sk-Key2
OPENROUTER_API_KEYS=sk-or-Key1
ANTHROPIC_API_KEYS=sk-ant-Key1

# Timeouts & Cooldowns
LLM_REQUEST_TIMEOUT_SECONDS=25
LLM_TOTAL_TIMEOUT_SECONDS=45
LLM_KEY_COOLDOWN_SECONDS=60
LLM_QUOTA_COOLDOWN_SECONDS=3600
LLM_MODEL_COOLDOWN_SECONDS=45
```

### 5.3 Structured JSON Config (Advanced Setup with Optional `quota_group`)

Multiple Google/Gemini keys in the same GCP project often share RPM/RPD quotas. Keys in `llm_roulette.json` may optionally specify a `quota_group` (default: each key is its own isolated group):

```json
{
  "strategy": "priority",
  "providers": {
    "google": {
      "keys": [
        { "env": "GOOGLE_KEY_1", "quota_group": "gcp_project_a" },
        { "env": "GOOGLE_KEY_2", "quota_group": "gcp_project_a" },
        { "env": "GOOGLE_KEY_3", "quota_group": "gcp_project_b" }
      ]
    }
  },
  "pools": {
    "chat": [
      {
        "id": "gemini-flash",
        "provider": "google",
        "model": "gemini-2.5-flash",
        "supports_tools": true,
        "supports_structured_output": true,
        "timeout_seconds": 25
      },
      {
        "id": "groq-llama70b",
        "provider": "groq",
        "model": "llama-3.3-70b-versatile",
        "supports_tools": true,
        "supports_structured_output": true,
        "timeout_seconds": 20
      },
      {
        "id": "openrouter-fallback",
        "provider": "openai_compatible",
        "model": "google/gemini-2.5-flash",
        "base_url": "[https://openrouter.ai/api/v1](https://openrouter.ai/api/v1)",
        "api_keys_env": "OPENROUTER_API_KEYS",
        "supports_tools": true,
        "supports_structured_output": true
      }
    ],
    "memory": [
      {
        "id": "gemini-flash-lite-mem",
        "provider": "google",
        "model": "gemini-2.5-flash-lite",
        "temperature": 0,
        "supports_tools": true,
        "supports_structured_output": true
      }
    ]
  }
}
```

### 5.4 Runtime Config Reload (`registry.reload_config()`)
`LLMRouterRegistry.reload_config()` validates the new config, builds new candidate/key pools, evicts stale cached clients, and atomically swaps the active registry state under the router lock. Active cooldown/disabled states are preserved **only** when stable identities match:
- **Key identity:** `(provider, key_id, key_hash)` where `key_hash` is a non-reversible SHA-256 digest of the secret (replacing a revoked key under the same env var resets it to `healthy`).
- **Model identity:** `(candidate_id, provider, model)` (changing the underlying model under the same `id` resets its cooldown).
- **Quota group identity:** `(provider, quota_group)`.

---

## 6. Health State, Error Classification & Selection Rules

### 6.1 Three-Level Health State
Maintain in-memory health states using `time.monotonic()`:
1. **Key state:** `healthy`, `cooling_down(until)`, or `disabled_invalid`.
2. **Quota group state (optional):** `healthy` or `cooling_down(until)`. Cool down a `quota_group` **only** when `QUOTA_EXHAUSTED` occurs or when the provider error gives explicit evidence that a rate limit is shared at the project/org scope; otherwise cool down only the individual key.
3. **Model state:** `healthy` or `cooling_down(until)` — independent of key health.

### 6.2 Provider-Specific Error Classification (`errors.py`)
Implement a lightweight per-provider dispatch (`classify_error(provider, exc) -> ErrorCategory`) returning normalized categories:

| `ErrorCategory` | Typical Signals | Health Action | Retry / Fallback Action |
| :--- | :--- | :--- | :--- |
| `RATE_LIMIT` | HTTP `429` without billing/daily quota text | Cool down individual key (`LLM_KEY_COOLDOWN_SECONDS` or `Retry-After`); cool down `quota_group` **only** if error explicitly indicates project/org scope | Try next healthy key (with 50–250 ms jitter if same provider), then next model |
| `QUOTA_EXHAUSTED` | HTTP `429` with `"exceeded your current quota"`, `"insufficient_quota"`, `"RESOURCE_EXHAUSTED"` | Cool down key **and** its `quota_group` (`LLM_QUOTA_COOLDOWN_SECONDS`) | Immediately try key in another `quota_group` or next model (no sleep) |
| `AUTHENTICATION` | HTTP `401`, `API_KEY_INVALID`, `AuthenticationError` | Mark key `disabled_invalid` & evict cached client | Immediately try next healthy key or next model |
| `PERMISSION` | HTTP `403` (region block, model access denied, project restriction) | Cool down `(model, key)` or model; **do not** blindly mark key `disabled_invalid` unless error explicitly states invalid/revoked key | Immediately try next model |
| `MODEL_OVERLOADED` | HTTP `500`, `502`, `503`, `504`, `529`, `ServiceUnavailable`, `APIConnectionError` | Keep key healthy; cool down model (`LLM_MODEL_COOLDOWN_SECONDS`) | Immediately try next healthy model (no sleep) |
| `TIMEOUT` | `asyncio.TimeoutError`, provider read timeout | Keep key healthy; cool down model (`LLM_MODEL_COOLDOWN_SECONDS`) | Immediately try next healthy model if total deadline allows |
| `INVALID_REQUEST` | HTTP `400`, invalid tool schema, content policy block | No cooldown | **Fail fast** — raise immediately |
| `UNKNOWN` | Unclassified exception / local serialization error | No cooldown | **Fail fast** (or max 1 retry) — never burn through every provider |

### 6.3 Selection, Capabilities, Deadline & Attempt Budget
- **Capability filtering:** Before selecting candidates, filter the pool by the call's requirements (`requires_tools`, `requires_structured_output`). Incompatible candidates are skipped and do not consume attempt budget.
- **Key eligibility rules per provider:**
  - If at least one key is `healthy` (and its `quota_group` is `healthy`): select a healthy key.
  - If all keys for a provider are `disabled_invalid`: **skip the provider entirely** (never attempt revoked credentials and never include them in the safety valve).
  - If all remaining non-disabled keys/models are `cooling_down`: apply the **all-exhausted safety valve** — add small jitter (50–250 ms) and try the single candidate with the earliest `cooldown_until` once.
- **Strategies:**
  - `priority` (default): Try compatible candidates in configured order; pick the first healthy key in a healthy `quota_group`.
  - `round_robin`: Advance an `asyncio.Lock`-guarded cursor **once per invocation** (never per streaming chunk or individual retry) across currently healthy compatible candidates. If the selected candidate fails during that invocation, fall back through the remaining healthy candidates normally.
- **Bounded latency:**
  - `LLM_TOTAL_TIMEOUT_SECONDS` (default `45s`): Overall deadline across all attempts in a single invocation. Remaining deadline caps each attempt's timeout (`min(candidate.timeout_seconds, remaining_deadline)`).
  - `max_total_attempts` (default `6`) and `max_keys_per_model` (default `2`): Cap retries per call while ensuring a degraded first provider does not starve a healthy fallback model.

---

## 7. Streaming, Cancellation, Concurrency & Security Semantics

### 7.1 Pre-Token vs. Mid-Stream Failures
- **First emitted output definition:** A chunk counts as emitted output only when it contains **non-empty text content** or a **tool-call delta** (empty keepalive/metadata-only chunks do not lock the stream).
- **Pre-first-output failure:** If candidate A fails before emitting output in `_astream`, catch, update health state, and transparently stream from candidate B.
- **Mid-stream failure:** Once output has been emitted to the caller, **do not** fall back or splice candidate B's output. Propagate the error so Phase D's `request_id` idempotency and frontend retry flow handle it cleanly.

### 7.2 Cancellation Semantics (`asyncio.CancelledError`)
`asyncio.CancelledError` must be caught and re-raised **immediately** before error classification:
- Never mark any key, `quota_group`, or model unhealthy.
- Never trigger fallback to another candidate.
- Never increment provider failure counters.

### 7.3 Async Safety & Client Cache
- Protect health mutations, cursors, and counters with an event-loop-safe `asyncio.Lock` (same loop-recreation pattern as [`_get_chat_idempotency_lock`](../backend/server/main.py#L80-L87)).
- Cache concrete provider clients by `(provider, model, key_id, key_hash, temperature, base_url)`. Evict cached entries when a key transitions to `disabled_invalid` or on `reload_config()`.
- Never store API keys or router objects inside LangGraph checkpoints or `AgentState`.

### 7.4 Security & Key Masking
- **Never log or return raw API keys or key suffixes.** Expose only opaque labels (e.g., `google#1`, `groq#2`).
- Guard `GET /llm/status` with `Depends(get_current_user_id)` to match `/memories` and `/briefing`.

---

## 8. Observability & Diagnostics API

### 8.1 `GET /llm/status`
Protected by `Depends(get_current_user_id)`. Returns pool health, opaque key labels, last-used metadata, and lightweight in-memory counters (`success_count`, `failure_count`, `fallback_count`):

```json
{
  "strategy": "priority",
  "counters": {
    "success_count": 42,
    "failure_count": 3,
    "fallback_count": 2
  },
  "pools": {
    "chat": [
      {
        "id": "gemini-flash",
        "provider": "google",
        "model": "gemini-2.5-flash",
        "status": "cooling_down",
        "cooldown_remaining_seconds": 32.4,
        "healthy_keys": 1,
        "total_keys": 3
      }
    ]
  },
  "providers": {
    "google": [
      { "label": "google#1", "quota_group": "gcp_project_a", "status": "cooling_down", "cooldown_remaining_seconds": 48.1, "reason": "RATE_LIMIT" },
      { "label": "google#2", "quota_group": "gcp_project_b", "status": "healthy", "cooldown_remaining_seconds": 0, "reason": null },
      { "label": "google#3", "quota_group": "gcp_project_c", "status": "disabled_invalid", "cooldown_remaining_seconds": null, "reason": "AUTHENTICATION" }
    ]
  },
  "last_used": {
    "chat": { "model_id": "groq-llama70b", "key_label": "groq#1", "at": "2026-12-04T16:40:00Z" }
  }
}
```

### 8.2 `GET /health`
Add `llm_ready: bool` and `healthy_chat_models: int` without breaking existing fields.

---

## 9. Proposed File Changes (Phase 1)

| File | Change |
| :--- | :--- |
| `backend/requirements.txt` | Add optional provider packages (`langchain-openai`, `langchain-groq`, `langchain-anthropic`) imported lazily so uninstalled providers log a warning and are skipped cleanly. |
| `backend/server/llm_router/{__init__,config,errors,registry,model}.py` *(new)* | Compact 5-file router package implementing config, error classification, health/selection registry, and `RoutedChatModel`. |
| `backend/server/database.py` | Add env config constants/loaders while preserving `GEMINI_MODEL`. |
| `backend/server/agent.py` | Update `get_base_llm()` to return `get_routed_chat_llm()` when roulette config is active (legacy single `ChatGoogleGenerativeAI` otherwise). |
| `backend/server/memory_tools.py` | Update `get_memory_llm()` to return `get_routed_memory_llm()`. |
| `backend/server/main.py` | Add `GET /llm/status` (`Depends(get_current_user_id)`) and enrich `GET /health`. |
| `backend/tests/test_llm_router.py` *(new)* | Unit, streaming, cancellation, concurrency, and integration tests. |

---

## 10. Implementation Milestones & Verification Gates

### Milestone 0 — Compatibility Spike (Mandatory First Step)
> **Do not build the full router yet.** Inspect installed versions of `langchain-core`, `langgraph`, `langmem`, and provider packages. Implement a minimal `RoutedChatModel(BaseChatModel)` PoC and verify with mocked providers that:
> 1. `bind_tools(tools)` + `ainvoke` preserves `AIMessage.tool_calls` and callback/run metadata.
> 2. `graph.astream_events(..., version="v2")` emits `on_chat_model_stream` chunks cleanly.
> 3. `langmem.create_memory_manager(routed_llm, schemas=[UserFact])` works with `with_structured_output`.
>
> Proceed to Milestone 1 only after these three contracts pass.

### Milestone 1 — Core Router (`llm_router/` + Unit Tests)
Implement `config.py`, `errors.py`, `registry.py`, and full `model.py`. Verify:
1. Key rotation on `429` (`RATE_LIMIT`) without cooling sibling keys unless shared quota scope is established; `quota_group` cooldown on `QUOTA_EXHAUSTED`.
2. `401` -> `disabled_invalid` + client cache eviction; all-`disabled_invalid` provider skipped entirely (no safety valve); `403` -> `PERMISSION` (not blindly disabled).
3. Cooldown recovery via mocked `time.monotonic()`.
4. Model fallback on `503`/timeout and capability filtering (`supports_tools=False` skipped when tools are bound).
5. `round_robin` advances once per invocation; `INVALID_REQUEST` / `UNKNOWN` fail-fast; `LLM_TOTAL_TIMEOUT_SECONDS` deadline enforced.
6. Streaming pre-first-output fallback (ignoring empty metadata chunks) vs. mid-stream error propagation; `asyncio.CancelledError` propagates without mutating health or counters; concurrent-request safety.
7. `reload_config()` preserves health state only when `(provider, key_id, key_hash)`, `(candidate_id, provider, model)`, and `(provider, quota_group)` match.

### Milestone 2 — Amica Integration & Regression Gate
Wire `database.py`, `agent.py`, `memory_tools.py`, and `main.py` (`GET /llm/status`, `GET /health`). Verify:
- Security test: `GET /llm/status` and log output contain zero raw keys or key suffixes.
- Full backend suite (`pytest`) and frontend build (`cd frontend && npm run build`) pass with zero regressions.