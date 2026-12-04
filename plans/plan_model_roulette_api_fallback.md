# Implementation Plan — Model Roulette & Multi-Key API Fallback

> Parent Spec: [`spec_model_roulette_api_fallback.md`](./spec_model_roulette_api_fallback.md) (Frozen Specification)  
> Scope: Phase 1 (Core Backend Router, Env/JSON Config, Diagnostics Endpoints, Tests)  
> Deferred to Phase 2: Runtime HTTP mutation endpoints (`/llm/keys`, `/llm/models/order`, `/llm/cooldowns/reset`) and Settings UI card in [`frontend/src/panels/settings.ts`](../frontend/src/panels/settings.ts)  
> Target Python Stack (verified in `backend/myenv`): `langchain-core 1.9.0`, `langgraph 1.2.11`, `langmem 0.0.30`, `langchain-google-genai 4.3.7`, `pydantic 2.13.4`, `fastapi 0.142.2`

---

## 1. Execution Strategy & Guardrails

1. **Zero breaking changes to existing behavior or tests:**
   - When no roulette configuration (`LLM_ROULETTE_CONFIG_PATH`, `LLM_ROULETTE_CONFIG`, anchored `llm_roulette.json`, `LLM_CHAT_MODELS`, `LLM_MEMORY_MODELS`, or `*_API_KEYS`) is present, [`agent.get_base_llm()`](../backend/server/agent.py#L118-L123) and [`memory_tools.get_memory_llm()`](../backend/server/memory_tools.py#L244-L249) continue returning `ChatGoogleGenerativeAI(model=GEMINI_MODEL)` exactly as today.
   - Keep `agent.get_base_llm()` and `agent.get_task_llm(tools)` as the exact entry points mocked by existing tests (`test_phase_a.py`, `test_phase_b.py`, `test_phase_c3.py`–`test_phase_c5.py`, `test_phase_d1.py`).
2. **Respect the Spec's Design Boundary:**
   - Route strictly on availability, key/quota health, and required capabilities (`supports_tools`, `supports_structured_output`). Do **not** add prompt-complexity routing, DB tables for keys, or per-provider concurrency semaphores in Phase 1.
3. **Mandatory Milestone 0 Gate:**
   - Validate `BaseChatModel` subclassing, `bind_tools`, `astream_events(..., version="v2")`, and `langmem.create_memory_manager(..., schemas=[UserFact])` against `langchain-core 1.9.0` / `langgraph 1.2.11` / `langmem 0.0.30` **before** building out the full registry.

---

## 2. Milestone 0 — Compatibility Spike (Mandatory First Step)

### Objective
Confirm exact `langchain-core 1.9.0`, `langgraph 1.2.11`, and `langmem 0.0.30` contracts for a delegating `BaseChatModel` proxy before writing the full `llm_router/` package.

### Concrete Checks to Implement & Run
Create the initial skeleton of `backend/server/llm_router/model.py` and a spike test class `TestCompatibilitySpike` in `backend/tests/test_llm_router.py`:

1. **`BaseChatModel` Pydantic v2 Field Setup (`langchain-core 1.9.0`):**
   - Verify which methods are abstract on `BaseChatModel` (`_generate`, `_llm_type`, and async `_agenerate` / `_astream`).
   - Verify non-serializable fields (registry reference, bound tools list, bound kwargs) work cleanly via Pydantic `PrivateAttr` or `model_config = ConfigDict(arbitrary_types_allowed=True)` without breaking LangGraph checkpointing or `bind_tools()` cloning.
   - Implement `_generate` raising `NotImplementedError` (or delegating synchronously if ever needed) since Amica's entire graph (`agent.py`, `main.py`, `memory_tools.py`) is async.
2. **Tool Binding (`bind_tools`):**
   - Verify `routed.bind_tools(tools, **kwargs)` returns a `RoutedChatModel` (or `Runnable`) that forwards `tools` and `kwargs` to a mock concrete `BaseChatModel.bind_tools(...)` at call time and returns an `AIMessage` with intact `tool_calls`.
3. **LangGraph Streaming (`astream_events(..., version="v2")`):**
   - Build a tiny single-node `StateGraph` calling the spiked `RoutedChatModel` and iterate `graph.astream_events(..., version="v2")`.
   - Confirm whether `BaseChatModel.astream` automatically emits `on_chat_model_stream` or requires `await run_manager.on_llm_new_token(chunk.text, chunk=chunk)` in `_astream`, ensuring zero duplicated or dropped events in [`stream_agent()`](../backend/server/agent.py#L1133-L1157).
4. **LangMem Structured Output (`langmem 0.0.30`):**
   - Inspect how `create_memory_manager(llm, schemas=[UserFact])` binds `UserFact` (whether it calls `llm.with_structured_output(...)` or `llm.bind_tools(...)`) on `langmem 0.0.30`.
   - Confirm `RoutedChatModel.with_structured_output(schema, **kwargs)` returns a `Runnable` that delegates `with_structured_output(...)` to the selected concrete candidate and passes `await manager.ainvoke(...)` with a mocked provider model.

**Exit Gate:** All 4 spike checks pass in `pytest` before proceeding to Milestone 1.

---

## 3. Milestone 1 — Core `backend/server/llm_router/` Package

Create the 5-file package under `backend/server/llm_router/`:

### 3.1 `backend/server/llm_router/config.py`
**Responsibility:** Parse, validate, and normalize configuration from JSON or env vars without retaining, serializing, or logging raw secrets.

- **Data Models (Pydantic v2):**
  - `KeyConfig`:
    - `key_id: str` (e.g., `"google#1"` or user-supplied label)
    - `provider: str` (`"google" | "groq" | "openai" | "openai_compatible" | "anthropic"`)
    - `secret: str = Field(..., repr=False, exclude=True)` (excluded from both `repr()` and Pydantic `model_dump()`/`model_dump_json()` serialization)
    - `key_hash: str` (non-reversible `hashlib.sha256(secret.encode()).hexdigest()`, internal identity only)
    - `quota_group: str` (defaults to `f"__isolated_{provider}_{key_id}"` when omitted)
  - `ModelCandidateConfig`:
    - `id: str` (unique within pool, e.g., `"gemini-flash"`)
    - `provider: str`
    - `model: str`
    - `base_url: Optional[str] = None`
    - `api_keys_env: Optional[str] = None` (optional override for `openai_compatible` entries)
    - `temperature: Optional[float] = None`
    - `supports_tools: bool = True`
    - `supports_structured_output: bool = True`
    - `timeout_seconds: float = 25.0`
    - `max_retries_per_model: Optional[int] = None`
  - `RouterConfig`:
    - `roulette_enabled: bool` (`False` only when no roulette env/file config is present)
    - `strategy: Literal["priority", "round_robin"] = "priority"`
    - `providers: dict[str, list[KeyConfig]]`
    - `pools: dict[Literal["chat", "memory"], list[ModelCandidateConfig]]`
    - `request_timeout_seconds: float = 25.0`
    - `total_timeout_seconds: float = 45.0`
    - `key_cooldown_seconds: float = 60.0`
    - `quota_cooldown_seconds: float = 3600.0`
    - `model_cooldown_seconds: float = 45.0`
    - `max_total_attempts: int = 6`
    - `max_keys_per_model: int = 2`

- **Explicit Precedence & Path Resolution (`load_router_config()`):**
  1. **`LLM_ROULETTE_CONFIG_PATH`** (explicit file path, highest priority)
  2. **`LLM_ROULETTE_CONFIG`** (inline JSON string)
  3. **Anchored default JSON file:** `Path(__file__).resolve().parents[2] / "llm_roulette.json"` (anchored to the `backend/` directory rather than CWD so running `pytest` from repo root vs. `backend/` resolves consistently)
     - For any JSON source: parse `"strategy"`, `"providers"` (`{"env": "GOOGLE_KEY_1", "quota_group": "..."}` — resolve secret from `os.getenv`), and `"pools"` (`"chat"`, `"memory"`). Skip missing/empty env secrets with a warning rather than storing empty strings.
  4. **Multi-key / multi-model env vars:**
     - Keys: parse comma-separated `GOOGLE_API_KEYS`, `GROQ_API_KEYS`, `OPENAI_API_KEYS`, `OPENROUTER_API_KEYS`, `ANTHROPIC_API_KEYS`; if a provider's plural var is unset, fall back to its singular var (`GOOGLE_API_KEY`, `GROQ_API_KEY`, `OPENAI_API_KEY`, `OPENROUTER_API_KEY`, `ANTHROPIC_API_KEY`). Deduplicate identical secrets while preserving order.
     - Models: parse `LLM_CHAT_MODELS` (`provider:model,...`) and `LLM_MEMORY_MODELS` (defaulting to `LLM_CHAT_MODELS` with `temperature=0` if unset). Validate `provider:model` split on first `:` (`split(":", 1)`).
  5. **Legacy fallback:** If none of the above are set, return `RouterConfig(roulette_enabled=False, ...)` populated with the single legacy `GEMINI_MODEL` + `GOOGLE_API_KEY` (if present).
- **Validation:** Reject invalid `strategy`, non-positive timeouts/cooldowns, empty model names, or duplicate candidate IDs with clear `ValueError` messages (never echoing raw secret values in validation errors) so `reload_config()` can abort cleanly without swapping state.

---

### 3.2 `backend/server/llm_router/errors.py`
**Responsibility:** Classify provider exceptions into normalized `ErrorCategory` values without importing optional provider SDKs as hard dependencies.

- **`ErrorCategory(str, Enum)`:**
  `RATE_LIMIT`, `QUOTA_EXHAUSTED`, `AUTHENTICATION`, `PERMISSION`, `MODEL_OVERLOADED`, `TIMEOUT`, `INVALID_REQUEST`, `UNKNOWN`.
- **`ClassifiedError` dataclass:**
  `category: ErrorCategory`, `status_code: Optional[int]`, `retry_after_seconds: Optional[float]`, `shared_quota_scope: bool`, `reason: str`.
- **Helper Extraction (`_extract_status_code`, `_extract_retry_after`, `_extract_message`):**
  - Inspect standard attributes across SDKs safely via `getattr`: `.status_code`, `.code`, `.http_status`, `.response.status_code`, and `.response.headers.get("retry-after")` (numeric seconds parsing, clamped to `>= 0`).
  - Handle nested LangChain / httpx / google-genai / OpenAI / Groq / Anthropic wrapper exceptions by checking `__cause__` / `__context__` one level deep if the outer exception lacks a status code.
- **Per-Provider Dispatch (`classify_error(provider: str, exc: BaseException) -> ClassifiedError`):**
  - **Timeout check first:** `isinstance(exc, (asyncio.TimeoutError, TimeoutError))` or exception class name containing `"Timeout"` (`ReadTimeout`, `ConnectTimeout`, `APITimeoutError`) -> `TIMEOUT`.
  - **Status `401` or `AuthenticationError` / `"API_KEY_INVALID"` / `"invalid_api_key"`:** -> `AUTHENTICATION`.
  - **Status `403` or `PermissionDeniedError`:** -> Check message; if it explicitly indicates invalid/revoked key -> `AUTHENTICATION`; otherwise (`region`, `model access`, `permission`) -> `PERMISSION`.
  - **Status `429` or `ResourceExhausted` / `RateLimitError`:**
    - Check quota phrases (`"exceeded your current quota"`, `"insufficient_quota"`, `"quota exceeded"`, `"billing"`, `"credit balance"`):
      - If matched -> `QUOTA_EXHAUSTED` (and `shared_quota_scope=True` for `google` / project-scoped errors or explicit `"project"`/`"organization"` quota text).
      - Else -> `RATE_LIMIT` (`shared_quota_scope=True` only if explicit org/project RPM text is present).
  - **Status `500`, `502`, `503`, `504`, `529`, `"overloaded"`, `ServiceUnavailable`, `APIConnectionError`, `InternalServerError`:** -> `MODEL_OVERLOADED`.
  - **Status `400`, `404`, `422`, `BadRequestError`, `InvalidArgument`, content policy / invalid tool schema:** -> `INVALID_REQUEST`.
  - **Anything else:** -> `UNKNOWN`.

---

### 3.3 `backend/server/llm_router/registry.py`
**Responsibility:** Thread-safe health state, cooldown tracking, capability-aware candidate selection, lazy client construction & caching, config reload, log sanitization, and masked status snapshots.

- **Runtime State Structures:**
  - `KeyRuntimeState`: `config: KeyConfig`, `status: Literal["healthy", "cooling_down", "disabled_invalid"]`, `cooldown_until: float = 0.0`, `last_reason: Optional[str] = None`.
  - `QuotaGroupRuntimeState`: `provider: str`, `quota_group: str`, `cooldown_until: float = 0.0`, `last_reason: Optional[str] = None`.
  - `ModelRuntimeState`: `config: ModelCandidateConfig`, `cooldown_until: float = 0.0`, `last_reason: Optional[str] = None`.
  - `AttemptTarget`: `pool: str`, `candidate: ModelCandidateConfig`, `key: KeyConfig`, `is_safety_valve: bool = False`, `needs_rate_limit_jitter: bool = False`.
  - `RouterMetrics`: `success_count`, `failure_count`, `fallback_count`, `last_used: dict[str, dict[str, str]]`.
- **Thread-Safe Synchronization:**
  - Use a single `self._lock = threading.Lock()` around all synchronous in-memory state reads/writes (`select_attempt`, `acquire_invocation_order`, `record_failure`, `record_success`, `reload_config`, `get_status_snapshot`).
  - **Rule:** Never hold `self._lock` across any `await` or network call. This guarantees thread safety (e.g., FastAPI `TestClient` worker threads) and cross-event-loop safety in `pytest` without event-loop-binding boilerplate.
- **Log Sanitization (`sanitize_log_message(text: str) -> str`):**
  - Replace any currently loaded `KeyConfig.secret` found in `text` with `"[REDACTED]"` before logging provider exceptions or warnings, ensuring SDK error messages can never leak raw API keys.
- **Lazy Provider Client Construction & Cache:**
  - Cache dict keyed by `(provider, model, key_id, key_hash, temperature, base_url, timeout_seconds)`.
  - `_build_concrete_client(candidate, key, timeout)`:
    - `"google"` -> `from langchain_google_genai import ChatGoogleGenerativeAI`; pass `model`, `google_api_key=key.secret`, `temperature` (if set), and `max_retries=0` (verify exact retry arg name on `langchain-google-genai 4.3.7` during Milestone 0/1).
    - `"openai"` -> `from langchain_openai import ChatOpenAI`; pass `model`, `api_key=key.secret`, `timeout=timeout`, `max_retries=0`.
    - `"openai_compatible"` -> `from langchain_openai import ChatOpenAI`; pass `model`, `api_key=key.secret`, `base_url=candidate.base_url`, `timeout=timeout`, `max_retries=0`.
    - `"groq"` -> `from langchain_groq import ChatGroq`; pass `model`, `api_key=key.secret`, `timeout=timeout`, `max_retries=0`.
    - `"anthropic"` -> `from langchain_anthropic import ChatAnthropic`; pass `model`, `api_key=key.secret`, `timeout=timeout`, `max_retries=0`.
  - **Missing SDK handling:** If `ImportError` occurs, log one warning for that provider, mark provider unavailable for the current config, and skip its candidates cleanly.
- **Candidate Selection Algorithm (`select_attempt(...)`):**
  - Given `pool_name`, `requires_tools`, `requires_structured_output`, `excluded_pairs: set[tuple[str, str]]`, `per_model_counts: dict[str, int]`, and optional `rr_start_index`:
    1. Auto-expire any `cooling_down` state where `now >= cooldown_until` (using injectable `clock: Callable[[], float] = time.monotonic` for deterministic testing).
    2. Filter pool candidates by capability (`supports_tools`, `supports_structured_output`).
    3. Rotate candidate list if `strategy == "round_robin"` using a cursor advanced **once at invocation start** (`acquire_invocation_order(...)`).
    4. Pass 1 (Healthy targets): Find first candidate where `model_state` is healthy, `per_model_counts[candidate.id] < max_keys_per_model`, and provider has at least one key where key is `healthy`, its `quota_group` is `healthy`, and `(candidate.id, key.key_id)` is not in `excluded_pairs`.
    5. Pass 2 (All-exhausted safety valve, only when `len(excluded_pairs) == 0` and no healthy target exists):
       - Collect all non-`disabled_invalid` `(candidate, key)` pairs from capability-compatible candidates whose provider isn't missing its SDK.
       - If none exist (e.g., all keys are `disabled_invalid`), return `None` immediately.
       - Otherwise pick the single `(candidate, key)` with the **minimum `max(model.cooldown_until, key.cooldown_until, group.cooldown_until)`** and mark `is_safety_valve=True` (caller applies 50–250 ms jitter and tries once).
- **Failure Recording (`record_failure(target, classified)`):**
  - `RATE_LIMIT`: Cool down `key` (`retry_after_seconds` or `key_cooldown_seconds`); cool down `quota_group` **only** if `classified.shared_quota_scope` is True.
  - `QUOTA_EXHAUSTED`: Cool down `key` **and** its `quota_group` (`retry_after_seconds` or `quota_cooldown_seconds`).
  - `AUTHENTICATION`: Mark `key` `disabled_invalid`, evict all cached clients for `(provider, key_id, key_hash)`.
  - `PERMISSION`: Cool down `candidate` (`model_cooldown_seconds`) — never mark key `disabled_invalid`.
  - `MODEL_OVERLOADED` / `TIMEOUT`: Cool down `candidate` (`model_cooldown_seconds`); keep key healthy.
  - `INVALID_REQUEST` / `UNKNOWN`: No cooldown; record failure counter.
  - Increment `fallback_count` when an invocation moves past its first failed attempt; increment `failure_count` only when the entire invocation fails.
- **Runtime Reload (`reload_config(new_config: Optional[RouterConfig] = None)`):**
  - Parse/validate `new_config` (or `load_router_config()`) **before** acquiring `self._lock`.
  - Under `self._lock`, migrate `KeyRuntimeState` only where `(provider, key_id, key_hash)` matches, `ModelRuntimeState` only where `(candidate_id, provider, model)` matches, and `QuotaGroupRuntimeState` only where `(provider, quota_group)` matches.
  - Evict cached clients whose key/model/hash is no longer present, and atomically swap active state.
- **Status Snapshot (`get_status_snapshot()`):**
  - Returns JSON-safe dict matching Spec Section 8.1: `strategy`, `counters`, `pools` (with `healthy_keys`, `total_keys`, `status`, `cooldown_remaining_seconds`), `providers` (opaque `label` e.g. `"google#1"`, `quota_group`, `status`, `cooldown_remaining_seconds`, `reason`), and `last_used`.
  - **Security invariant:** Never expose raw keys, key suffixes, or `key_hash` in `get_status_snapshot()`.

---

### 3.4 `backend/server/llm_router/model.py`
**Responsibility:** Expose `RoutedChatModel(BaseChatModel)` and `_RoutedStructuredOutputRunnable(Runnable)` so all LangGraph, LangMem, and direct `ainvoke` callers get transparent failover.

- **`RoutedChatModel(BaseChatModel)`:**
  - Fields: `pool_name: Literal["chat", "memory"] = "chat"`, `default_temperature: Optional[float] = None`.
  - Private attributes: `_registry: Optional[LLMRouterRegistry]`, `_bound_tools: list[Any]`, `_bound_kwargs: dict[str, Any]`, `_requires_tools: bool = False`.
  - `bind_tools(tools, **kwargs) -> RoutedChatModel`: returns a shallow copy with `_bound_tools=list(tools)`, `_bound_kwargs=dict(kwargs)`, `_requires_tools=bool(tools)`.
  - `with_structured_output(schema, **kwargs) -> Runnable`: returns `_RoutedStructuredOutputRunnable(router=self, schema=schema, kwargs=kwargs)`.
  - **Shared Attempt Loop (`_run_with_failover` / `_stream_with_failover`):**
    1. Compute `deadline = clock() + config.total_timeout_seconds`.
    2. Acquire round-robin start index once at the start of the call (`registry.acquire_invocation_order(pool_name)`).
    3. Loop up to `config.max_total_attempts`:
       - Check `remaining = deadline - clock()`; if `remaining <= 0`, raise `TimeoutError` (or last captured error).
       - Request next `AttemptTarget` from registry; if `None`, raise last error (or `RuntimeError("No eligible LLM candidates available")`).
       - If `target.is_safety_valve` or `same_provider_rate_limit_retry`, `await asyncio.sleep(random.uniform(0.05, 0.25))`.
       - Build/fetch concrete client from registry; apply `.bind_tools(_bound_tools, **_bound_kwargs)` if `_bound_tools`.
       - Compute `attempt_timeout = min(target.candidate.timeout_seconds, remaining)`.
       - Execute inside `asyncio.wait_for(..., timeout=attempt_timeout)`.
       - Catch `asyncio.CancelledError` **first** -> re-raise immediately without touching registry health or counters.
       - On exception -> log via `registry.sanitize_log_message(str(exc))` -> `classified = classify_error(target.candidate.provider, exc)` -> `registry.record_failure(target, classified)`. If `classified.category in (INVALID_REQUEST, UNKNOWN)` -> re-raise immediately. If `target.is_safety_valve` -> re-raise immediately (only try safety valve once). Otherwise continue loop to next candidate.
       - On success -> `registry.record_success(target, pool_name)` -> return `ChatResult`.
  - **`_astream` specifics:**
    - Track `emitted_output = False` per invocation.
    - Apply Milestone 0's verified `run_manager` behavior so `on_chat_model_stream` fires once per chunk without duplication.
    - Determine `has_output = bool(extract_text_content(chunk.message.content)) or bool(getattr(chunk.message, "tool_call_chunks", None)) or bool(getattr(chunk.message, "tool_calls", None))`.
    - Once `has_output` is True, set `emitted_output = True`.
    - If an exception occurs while iterating:
      - `asyncio.CancelledError` -> re-raise immediately.
      - If `emitted_output` is True -> do **not** call fallback; log sanitized error and re-raise immediately.
      - If `emitted_output` is False -> classify, record failure, and continue to next candidate in the attempt loop.
    - Enforce `attempt_timeout` across stream setup + chunk consumption using a deadline helper (`asyncio.timeout(...)` on Python 3.11+ or `asyncio.wait_for(anext(stream), timeout=...)`).
- **`_RoutedStructuredOutputRunnable(Runnable)`:**
  - Implements `ainvoke(input, config=None, **kwargs)` using the exact same registry attempt loop (`requires_structured_output=True`), calling `concrete_client.with_structured_output(schema, **kwargs).ainvoke(input, config=config)` per candidate.

---

### 3.5 `backend/server/llm_router/__init__.py`
Exports:
- `get_router_registry() -> LLMRouterRegistry` (lazily initialized singleton)
- `reset_router_registry() -> None` (test helper, clears cached singleton)
- `get_routed_chat_llm() -> RoutedChatModel`
- `get_routed_memory_llm() -> RoutedChatModel`
- `RoutedChatModel`, `LLMRouterRegistry`

---

## 4. Milestone 2 — Integration into Existing Amica Files

### 4.1 `backend/requirements.txt`
Add optional provider packages cleanly:
```text
langchain-openai>=0.2.0
langchain-groq>=0.2.0
langchain-anthropic>=0.3.0
```
*(All non-Google provider imports remain lazy inside `_build_concrete_client` with `ImportError` handling so environments that haven't installed extra providers still boot and run Google-only configs.)*

### 4.2 `backend/server/database.py`
Keep `GEMINI_MODEL = os.getenv("GEMINI_MODEL", "gemini-3.5-flash-lite")` untouched for backward compatibility, and have `llm_router/config.py` read `GEMINI_MODEL` cleanly with zero circular imports.

### 4.3 `backend/server/agent.py`
- Update [`get_base_llm()`](../backend/server/agent.py#L118-L123):
  - Check `get_router_registry().is_roulette_enabled()`.
  - If enabled, lazily initialize and return `get_routed_chat_llm()`.
  - Otherwise, retain `ChatGoogleGenerativeAI(model=GEMINI_MODEL)`.
- [`get_task_llm(tools)`](../backend/server/agent.py#L126-L129) continues calling `get_base_llm().bind_tools(tools_to_bind)` unchanged.
- Verify [`extract_text_content()`](../backend/server/agent.py#L305) handles any OpenAI/Groq/Anthropic `AIMessage.content` shape (string or list of content blocks).

### 4.4 `backend/server/memory_tools.py`
- Update [`get_memory_llm()`](../backend/server/memory_tools.py#L244-L249):
  - If `get_router_registry().is_roulette_enabled()` is True, lazily initialize and return `get_routed_memory_llm()`.
  - Otherwise, retain `ChatGoogleGenerativeAI(model=GEMINI_MODEL, temperature=0)`.

### 4.5 `backend/server/main.py`
- Import `get_router_registry` from `llm_router`.
- Add `GET /llm/status`:
  ```python
  @app.get("/llm/status")
  async def llm_status(user_id: str = Depends(get_current_user_id)):
      return get_router_registry().get_status_snapshot()
  ```
- Update `GET /health` ([`main.py#L507-L509`](../backend/server/main.py#L507-L509)) to include `llm_ready` and `healthy_chat_models` computed via `get_router_registry().get_health_summary()` (never exposing keys or failing `/health` if no keys are configured in test environments — simply report `"llm_ready": False, "healthy_chat_models": 0` when unconfigured).

---

## 5. Milestone 3 — Test & Verification Plan

### 5.1 New Test Suite: `backend/tests/test_llm_router.py`
Follow Amica's `unittest.TestCase` + `unittest.IsolatedAsyncioTestCase` / `asyncio.run` + `TestClient` pattern (matching `test_phase_d1.py`) with mocked concrete chat models (zero real network calls):

| Test Group | Cases Covered |
| :--- | :--- |
| **Milestone 0 Spike** | `bind_tools` preserves `tool_calls`; LangGraph `astream_events(..., version="v2")` emits `on_chat_model_stream` without duplication; `langmem.create_memory_manager(..., schemas=[UserFact])` works via `with_structured_output`. |
| **Config & Reload** | Precedence (`LLM_ROULETTE_CONFIG_PATH` > `LLM_ROULETTE_CONFIG` > anchored `llm_roulette.json` > multi-key env > legacy); `quota_group` parsing; `KeyConfig.model_dump()` / `repr()` excludes `secret`; `reload_config()` preserves health only when `(provider, key_id, key_hash)`, `(candidate_id, provider, model)`, and `(provider, quota_group)` match. |
| **Error Classification** | `429` RPM -> `RATE_LIMIT`; `429` quota/billing -> `QUOTA_EXHAUSTED` + `shared_quota_scope`; `401`/`API_KEY_INVALID` -> `AUTHENTICATION`; `403` region/access -> `PERMISSION`; `503`/`529`/connection -> `MODEL_OVERLOADED`; `asyncio.TimeoutError` -> `TIMEOUT`; `400` -> `INVALID_REQUEST`; unclassified -> `UNKNOWN`. |
| **Key & Model Routing** | `429` rotates key without cooling sibling keys in different `quota_group`; `QUOTA_EXHAUSTED` cools entire `quota_group`; `401` marks `disabled_invalid` and evicts cached client; all-`disabled_invalid` provider skipped even in safety valve; `403` does not mark key `disabled_invalid`; `503`/timeout triggers model fallback; `time.monotonic()` mock verifies cooldown expiry; capability filtering skips `supports_tools=False`; `round_robin` advances once per call; `INVALID_REQUEST`/`UNKNOWN` fail fast; `LLM_TOTAL_TIMEOUT_SECONDS` caps overall invocation; missing optional provider SDK skips cleanly. |
| **Streaming & Concurrency** | Pre-first-output failure falls back cleanly (ignoring empty metadata chunks); post-first-output failure propagates without splicing; `asyncio.CancelledError` re-raises immediately with zero health/counter mutations; concurrent `asyncio.gather` calls and multi-threaded `threading.Lock` access remain race-free across event loops. |
| **Integration & Security** | `GET /llm/status` enforces dependency & returns zero raw keys, key suffixes, or `key_hash`; `GET /health` includes `llm_ready` and `healthy_chat_models`; captured `amica.*` logs redact raw keys from provider exceptions; legacy mode preserves `ChatGoogleGenerativeAI` when roulette env is absent. |

### 5.2 Regression Verification Commands
Run after Milestone 2 completion:
1. **New router suite:**
   `backend\myenv\Scripts\python.exe -m pytest backend\tests\test_llm_router.py -v`
2. **Full backend test suite:**
   `backend\myenv\Scripts\python.exe -m pytest backend\tests`
3. **Frontend build check:**
   `cd frontend && npm run build`

---

## 6. Recommended Execution Sequence

1. **Step 1 (Spike):** Create `backend/server/llm_router/__init__.py` and minimal `model.py` + `TestCompatibilitySpike` in `backend/tests/test_llm_router.py`; run pytest to lock down `langchain-core 1.9.0` / `langgraph 1.2.11` / `langmem 0.0.30` interfaces.
2. **Step 2 (Config & Errors):** Implement `config.py` (with `exclude=True`/`repr=False` secrets and anchored default JSON path) and `errors.py` + unit tests for config precedence, `reload_config` identity hashing, and provider error classification.
3. **Step 3 (Registry):** Implement `registry.py` (with `threading.Lock` and `sanitize_log_message`) + unit tests for health states, `quota_group`, cooldown recovery, client cache eviction, safety valve, capability filtering, and `round_robin`.
4. **Step 4 (Full `RoutedChatModel`):** Expand `model.py` with deadline enforcement, attempt budget, `_astream` pre/post-output logic, `CancelledError` handling, and `with_structured_output` fallback.
5. **Step 5 (Amica Wiring):** Update `requirements.txt`, `agent.py`, `memory_tools.py`, and `main.py` (`GET /llm/status`, `GET /health`), add integration/security tests, and run full `pytest` + `npm run build`.