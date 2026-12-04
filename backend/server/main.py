"""
Amica Backend — FastAPI Server
Serves the async LangGraph chat agent and task management REST API.
"""

from __future__ import annotations

import asyncio
import json
import logging
from contextlib import asynccontextmanager
from datetime import datetime, timezone
from typing import Optional

from fastapi import BackgroundTasks, Depends, FastAPI, HTTPException, Query
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import StreamingResponse
from pydantic import BaseModel

from agent import (
    get_thread_history,
    initialize_graph,
    run_agent,
    shutdown_graph,
    stream_agent,
)
from database import (
    ALLOWED_ORIGINS,
    complete_task_record,
    delete_memory,
    delete_task_record,
    init_db,
    list_memories,
    list_task_records,
    parse_uuid,
    update_memory,
    validate_memory_category,
)
from memory_tools import (
    _is_short_confirmation,
    current_user_id_var,
    run_background_memory_extraction,
)

logger = logging.getLogger("amica.api")


def selector_loop_factory() -> asyncio.AbstractEventLoop:
    """Return a SelectorEventLoop (required on Windows for psycopg async)."""
    return asyncio.SelectorEventLoop()


def _iso_now() -> str:
    return datetime.now(timezone.utc).isoformat()


# ---------------------------------------------------------------------------
# Auth Dependency Stub
# ---------------------------------------------------------------------------
def get_current_user_id() -> str:
    """Resolve the current user ID server-side (auth stub for single-user mode)."""
    return "default_user"


async def _resolve_prev_assistant_question(
    user_message: str,
    thread_id: str,
) -> Optional[str]:
    """Fetch the prior assistant question only when user_message is a short confirmation."""
    if not _is_short_confirmation(user_message):
        return None
    try:
        history = await get_thread_history(thread_id)
        if history and history[-1].get("role") == "assistant":
            return history[-1].get("content")
    except Exception:
        logger.debug("Could not fetch prior assistant question for thread_id=%s", thread_id)
    return None


# ---------------------------------------------------------------------------
# Lifespan — initialize DB and async graph on startup, close pool on shutdown
# ---------------------------------------------------------------------------
@asynccontextmanager
async def lifespan(app: FastAPI):
    """Initialize database and async agent graph on startup."""
    print("[*] Starting Amica backend...")
    init_db()
    await initialize_graph()
    print("[OK] Amica backend ready!")
    yield
    await shutdown_graph()
    print("[*] Shutting down Amica backend.")


# ---------------------------------------------------------------------------
# App Setup
# ---------------------------------------------------------------------------
app = FastAPI(
    title="Amica API",
    description="AI-Powered Personal Life Assistant — Backend API",
    version="0.3.0",
    lifespan=lifespan,
)

app.add_middleware(
    CORSMiddleware,
    allow_origins=ALLOWED_ORIGINS,
    allow_credentials=True,
    allow_methods=["*"],
    allow_headers=["*"],
)


# ---------------------------------------------------------------------------
# Request / Response Models
# ---------------------------------------------------------------------------
class ChatRequest(BaseModel):
    message: str
    thread_id: Optional[str] = "default"


class ChatResponse(BaseModel):
    response: str
    timestamp: str
    thread_id: str


class MemoryUpdateRequest(BaseModel):
    content: Optional[str] = None
    category: Optional[str] = None


# ---------------------------------------------------------------------------
# Health & Info Routes
# ---------------------------------------------------------------------------
@app.get("/")
async def root():
    return {
        "name": "Amica API",
        "version": "0.3.0",
        "status": "online",
        "description": "AI-Powered Personal Life Assistant",
        "features": ["chat", "task_management", "postgresql_memory"],
    }


@app.get("/health")
async def health():
    return {"status": "healthy", "timestamp": _iso_now()}


# ---------------------------------------------------------------------------
# Chat Routes
# ---------------------------------------------------------------------------
@app.post("/chat", response_model=ChatResponse)
async def chat(
    request: ChatRequest,
    background_tasks: BackgroundTasks,
    user_id: str = Depends(get_current_user_id),
):
    """Send a message to Amica and get a response."""
    if not request.message.strip():
        raise HTTPException(status_code=400, detail="Message cannot be empty")

    thread_id = request.thread_id or "default"
    prev_assistant_question = await _resolve_prev_assistant_question(
        request.message, thread_id
    )
    token = current_user_id_var.set(user_id)
    try:
        response = await run_agent(request.message, thread_id=thread_id)
        background_tasks.add_task(
            run_background_memory_extraction,
            request.message,
            user_id=user_id,
            prev_assistant_question=prev_assistant_question,
        )
        return ChatResponse(
            response=response,
            timestamp=_iso_now(),
            thread_id=thread_id,
        )
    except Exception:
        logger.exception("Agent error during /chat")
        raise HTTPException(status_code=500, detail="Failed to generate response")
    finally:
        current_user_id_var.reset(token)


@app.post("/chat/stream")
async def chat_stream(
    request: ChatRequest,
    background_tasks: BackgroundTasks,
    user_id: str = Depends(get_current_user_id),
):
    """Stream Amica's response token-by-token using Server-Sent Events (SSE)."""
    if not request.message.strip():
        raise HTTPException(status_code=400, detail="Message cannot be empty")

    thread_id = request.thread_id or "default"
    prev_assistant_question = await _resolve_prev_assistant_question(
        request.message, thread_id
    )

    async def event_generator():
        token = current_user_id_var.set(user_id)
        try:
            async for chunk in stream_agent(request.message, thread_id=thread_id):
                yield f"data: {json.dumps({'token': chunk})}\n\n"

            background_tasks.add_task(
                run_background_memory_extraction,
                request.message,
                user_id=user_id,
                prev_assistant_question=prev_assistant_question,
            )
            yield f"data: {json.dumps({'done': True, 'timestamp': _iso_now(), 'thread_id': thread_id})}\n\n"
        except Exception:
            logger.exception("Streaming error during /chat/stream")
            yield f"data: {json.dumps({'error': 'Unable to complete streamed response'})}\n\n"
        finally:
            current_user_id_var.reset(token)

    return StreamingResponse(
        event_generator(),
        media_type="text/event-stream",
        background=background_tasks,
        headers={
            "Cache-Control": "no-cache",
            "Connection": "keep-alive",
            "X-Accel-Buffering": "no",
        },
    )


@app.get("/chat/history/{thread_id}")
async def get_chat_history(
    thread_id: str,
    user_id: str = Depends(get_current_user_id),
):
    """Return ordered user/assistant conversation history for a thread."""
    if not thread_id.strip():
        raise HTTPException(status_code=400, detail="Invalid thread ID")

    try:
        history = await get_thread_history(thread_id)
        return {"thread_id": thread_id, "messages": history}
    except Exception:
        logger.exception("Error retrieving chat history for thread_id=%s", thread_id)
        raise HTTPException(status_code=500, detail="Failed to load chat history")


# ---------------------------------------------------------------------------
# Long-Term Memory Routes
# ---------------------------------------------------------------------------
@app.get("/memories")
async def get_memories_endpoint(
    category: Optional[str] = Query(default=None),
    limit: int = Query(default=100, ge=1, le=500),
    offset: int = Query(default=0, ge=0),
    user_id: str = Depends(get_current_user_id),
):
    """List stored long-term memories for the current user."""
    if category is not None and category.strip():
        try:
            validate_memory_category(category)
        except ValueError as e:
            raise HTTPException(status_code=400, detail=str(e))

    try:
        memories = list_memories(
            category=category,
            limit=limit,
            offset=offset,
            user_id=user_id,
        )
        return {"memories": memories, "count": len(memories)}
    except Exception:
        logger.exception("Database error during GET /memories")
        raise HTTPException(status_code=500, detail="Database error")


@app.patch("/memories/{memory_id}")
async def update_memory_endpoint(
    memory_id: str,
    body: MemoryUpdateRequest,
    user_id: str = Depends(get_current_user_id),
):
    """Update a stored memory's content and/or category."""
    if parse_uuid(memory_id) is None:
        raise HTTPException(status_code=400, detail="Invalid memory ID")

    if body.content is None and body.category is None:
        raise HTTPException(
            status_code=400,
            detail="At least one of 'content' or 'category' must be provided",
        )

    if body.category is not None:
        try:
            validate_memory_category(body.category)
        except ValueError as e:
            raise HTTPException(status_code=400, detail=str(e))

    if body.content is not None and not body.content.strip():
        raise HTTPException(status_code=400, detail="Memory content cannot be empty")

    try:
        updated = update_memory(
            memory_id=memory_id,
            content=body.content,
            category=body.category,
            user_id=user_id,
        )
    except ValueError as e:
        raise HTTPException(status_code=400, detail=str(e))
    except Exception:
        logger.exception("Database error during PATCH /memories/%s", memory_id)
        raise HTTPException(status_code=500, detail="Database error")

    if updated is None:
        raise HTTPException(status_code=404, detail="Memory not found")

    return {"memory": updated}


@app.delete("/memories/{memory_id}")
async def delete_memory_endpoint(
    memory_id: str,
    user_id: str = Depends(get_current_user_id),
):
    """Delete a stored memory by UUID or normalized key."""
    try:
        deleted = delete_memory(memory_id, user_id=user_id)
    except Exception:
        logger.exception("Database error during DELETE /memories/%s", memory_id)
        raise HTTPException(status_code=500, detail="Database error")

    if not deleted:
        raise HTTPException(status_code=404, detail="Memory not found")

    return {"message": f"Memory '{memory_id}' deleted"}


# ---------------------------------------------------------------------------
# Task & Schedule Routes
# ---------------------------------------------------------------------------
@app.get("/tasks")
async def list_tasks():
    """Return non-completed tasks ordered by due date and time."""
    try:
        tasks = list_task_records(exclude_completed=True)
        return {"tasks": tasks, "count": len(tasks)}
    except Exception:
        logger.exception("Database error during GET /tasks")
        raise HTTPException(status_code=500, detail="Database error")


@app.get("/tasks/all")
async def list_all_tasks():
    """Return all tasks (including completed), ordered by created_at descending."""
    try:
        tasks = list_task_records(order_by_created_desc=True)
        return {"tasks": tasks, "count": len(tasks)}
    except Exception:
        logger.exception("Database error during GET /tasks/all")
        raise HTTPException(status_code=500, detail="Database error")


@app.get("/schedule")
async def get_schedule():
    """Return scheduled (dated, non-completed) tasks ordered chronologically."""
    try:
        tasks = list_task_records(exclude_completed=True, scheduled_only=True)
        return {"tasks": tasks, "count": len(tasks)}
    except Exception:
        logger.exception("Database error during GET /schedule")
        raise HTTPException(status_code=500, detail="Database error")


@app.patch("/tasks/{task_id}/complete")
async def complete_task_endpoint(task_id: str):
    """Mark a task as completed via REST."""
    try:
        task, code = complete_task_record(task_id)
    except Exception:
        logger.exception("Database error during PATCH /tasks/%s/complete", task_id)
        raise HTTPException(status_code=500, detail="Database error")

    if code == "invalid_id":
        raise HTTPException(status_code=400, detail="Invalid task ID")
    if code == "not_found":
        raise HTTPException(status_code=404, detail="Task not found")
    if code == "blocked":
        blockers = ", ".join(b["title"] for b in (task or {}).get("blocking_tasks", []))
        raise HTTPException(
            status_code=409,
            detail=f"Task is blocked by incomplete dependencies: {blockers}",
        )
    return {"message": f"Task '{task['title']}' completed", "task": task}


@app.delete("/tasks/{task_id}")
async def delete_task_endpoint(task_id: str):
    """Delete a task via REST."""
    try:
        title, code = delete_task_record(task_id)
    except Exception:
        logger.exception("Database error during DELETE /tasks/%s", task_id)
        raise HTTPException(status_code=500, detail="Database error")

    if code == "invalid_id":
        raise HTTPException(status_code=400, detail="Invalid task ID")
    if code == "not_found":
        raise HTTPException(status_code=404, detail="Task not found")
    return {"message": f"Task '{title}' deleted"}
