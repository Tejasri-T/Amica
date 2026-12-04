---
trigger: glob
globs: "backend/**/*.py"
---

# Backend Python & Database Rules

## Database & Schema
- Scope every `UserMemory` query, upsert, update, and delete by `user_id` (defaulting to `"default_user"`).
- Enforce `UniqueConstraint("user_id", "key")` on `user_memories`.
- Validate `category` against `ALLOWED_MEMORY_CATEGORIES`: `preference`, `lifestyle`, `wardrobe`, `health`, `nutrition`, `routine`, `goal`, `fact`.
- Normalize every memory `key` to lowercase `snake_case` (max 120 chars) via `normalize_memory_key()` before querying or upserting.
- Cap `get_memory_summary()` by a character budget (`max_chars=1500`) ordered by `updated_at DESC`, not an unbounded row count.

## FastAPI Endpoints
- Validate UUID path parameters explicitly; return `400` for malformed UUIDs or invalid categories, and `404` for missing records.
- `DELETE /memories/{memory_id}` and `forget_memory()` must accept either a UUID or a normalized `key`.
- `GET /chat/history/{thread_id}` must preserve message order and strip internal `ToolMessage` and tool-call-only `AIMessage` artifacts.

## Code Quality
- Use Pydantic v2 models for request bodies and structured LLM outputs.
- Wrap all background tasks in `try/except` with structured error logging so failures never surface as unhandled task exceptions.
- Keep extraction (`extract_memories_with_langmem`) strictly decoupled from validation and persistence (`validate_and_persist_memories`).