---
trigger: glob
globs: "frontend/**/*.ts"
---

# Frontend TypeScript Rules

- Maintain strict TypeScript typing; `npm run build` must pass with zero errors.
- Persist the active conversation thread ID in `localStorage` under the key `amica_thread_id`.
- On boot, hydrate the chat viewport from `GET /chat/history/{thread_id}` before accepting new messages.
- The "New Chat" action must rotate `amica_thread_id` and reset the UI viewport without deleting previous threads on the backend.
- The `Memory` sidebar panel must group items by category, display a subtle source indicator (`explicit` vs `auto`), and support both inline editing (`PATCH /memories/{id}`) and deletion (`DELETE /memories/{id}`).
- Handle API errors gracefully in the UI without crashing the active chat session.