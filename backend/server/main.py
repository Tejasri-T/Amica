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

from fastapi import FastAPI, HTTPException
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import StreamingResponse
from pydantic import BaseModel

from agent import initialize_graph, run_agent, shutdown_graph, stream_agent
from database import (
    ALLOWED_ORIGINS,
    complete_task_record,
    delete_task_record,
    init_db,
    list_task_records,
)

logger = logging.getLogger("amica.api")


def selector_loop_factory() -> asyncio.AbstractEventLoop:
    """Return a SelectorEventLoop (required on Windows for psycopg async)."""
    return asyncio.SelectorEventLoop()


def _iso_now() -> str:
    return datetime.now(timezone.utc).isoformat()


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
async def chat(request: ChatRequest):
    """Send a message to Amica and get a response."""
    if not request.message.strip():
        raise HTTPException(status_code=400, detail="Message cannot be empty")

    thread_id = request.thread_id or "default"
    try:
        response = await run_agent(request.message, thread_id=thread_id)
        return ChatResponse(
            response=response,
            timestamp=_iso_now(),
            thread_id=thread_id,
        )
    except Exception:
        logger.exception("Agent error during /chat")
        raise HTTPException(status_code=500, detail="Failed to generate response")


@app.post("/chat/stream")
async def chat_stream(request: ChatRequest):
    """Stream Amica's response token-by-token using Server-Sent Events (SSE)."""
    if not request.message.strip():
        raise HTTPException(status_code=400, detail="Message cannot be empty")

    thread_id = request.thread_id or "default"

    async def event_generator():
        try:
            async for token in stream_agent(request.message, thread_id=thread_id):
                yield f"data: {json.dumps({'token': token})}\n\n"

            yield f"data: {json.dumps({'done': True, 'timestamp': _iso_now(), 'thread_id': thread_id})}\n\n"
        except Exception:
            logger.exception("Streaming error during /chat/stream")
            yield f"data: {json.dumps({'error': 'Unable to complete streamed response'})}\n\n"

    return StreamingResponse(
        event_generator(),
        media_type="text/event-stream",
        headers={
            "Cache-Control": "no-cache",
            "Connection": "keep-alive",
            "X-Accel-Buffering": "no",
        },
    )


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
