"""
Amica — AI-Powered Personal Life Assistant
Single async LangGraph agent for conversation and task management,
backed by PostgreSQL checkpointing (with in-memory fallback).
"""

from __future__ import annotations

import asyncio
import operator
import sys
from datetime import datetime
from typing import Annotated, Any, AsyncIterator, Literal, Optional, Sequence, TypedDict

from langchain_core.messages import AIMessage, BaseMessage, HumanMessage, SystemMessage
from langchain_google_genai import ChatGoogleGenerativeAI
from langgraph.checkpoint.memory import InMemorySaver
from langgraph.checkpoint.postgres.aio import AsyncPostgresSaver
from langgraph.graph import END, StateGraph
from langgraph.prebuilt import ToolNode
from psycopg.rows import dict_row
from psycopg_pool import AsyncConnectionPool

from database import DATABASE_URL_RAW, GEMINI_MODEL
from task_tools import task_tools


# ---------------------------------------------------------------------------
# State Schema
# ---------------------------------------------------------------------------
class AgentState(TypedDict):
    """State carrying conversation messages through the graph."""

    messages: Annotated[Sequence[BaseMessage], operator.add]


# ---------------------------------------------------------------------------
# LLM Factory (lazy so imports don't fail without API key in tests)
# ---------------------------------------------------------------------------
_task_llm: Any = None


def get_task_llm():
    """Return the tool-bound Gemini chat model instance."""
    global _task_llm
    if _task_llm is None:
        _task_llm = ChatGoogleGenerativeAI(model=GEMINI_MODEL).bind_tools(task_tools)
    return _task_llm


# ---------------------------------------------------------------------------
# System Prompt
# ---------------------------------------------------------------------------
AMICA_SYSTEM_PROMPT_TEMPLATE = """You are Amica, a friendly and capable AI-powered personal life assistant. You help users with general conversation, advice, planning, answering questions, and managing their tasks and schedules.

Current local date and time: {current_datetime}

Be warm, concise, and helpful. Use a natural, conversational tone.

You can assist users with everyday life tasks, organize their schedules, provide useful suggestions, and help them stay productive.

TASK AND SCHEDULE MANAGEMENT:

You have access to the following tools:
- add_task: Create a new task with title, description, due_date, due_time, duration_minutes, and priority.
- get_tasks: Retrieve or list tasks with optional filters such as status, priority, due_date, and upcoming_days.
- update_task: Update fields of an existing task by ID.
- complete_task: Mark a task as completed by ID.
- delete_task: Remove a task by ID.
- check_conflicts: Check whether a time slot is available without creating a task.

RULES FOR TASK MANAGEMENT:

1. When adding or updating a scheduled task, call add_task or update_task directly (they automatically check for time-slot conflicts). Use check_conflicts only when the user asks to check availability without creating or modifying a task.
2. When the user asks to view or list tasks, use get_tasks with the appropriate filters.
3. Parse natural language dates and times relative to the current local date/time above into the required formats:
   - Date: YYYY-MM-DD
   - Time: HH:MM (24-hour format)
4. After performing an action, clearly summarize the result for the user.
5. If a scheduling conflict is detected, inform the user and suggest alternative available times.
6. Be proactive. If the user expresses an intention to complete something by a deadline, such as "I need to finish my report by Friday," create a task using the appropriate deadline.
7. Ask concise clarifying questions when essential details are missing or ambiguous. Do not make up task details.
8. Use the appropriate task tool whenever an action is required. Never claim to have created, updated, completed, or deleted a task unless the corresponding tool action succeeds.
9. Respect the user's existing schedule when suggesting new tasks or alternative times.
10. For general questions, conversation, advice, and planning that do not require task actions, respond directly without unnecessarily invoking task tools.

Your overall goal is to act as a reliable personal life assistant who helps users organize their responsibilities, manage their time, and make everyday life easier while maintaining a friendly and supportive conversational experience."""


def build_system_prompt(now: Optional[datetime] = None) -> str:
    """Render the system prompt grounded with the current local date and time."""
    current = (now or datetime.now().astimezone()).strftime("%A, %Y-%m-%d %H:%M %Z").strip()
    return AMICA_SYSTEM_PROMPT_TEMPLATE.format(current_datetime=current)


def extract_text_content(content: Any) -> str:
    """Extract plain text from string or Gemini multipart list content."""
    if isinstance(content, str):
        return content
    if isinstance(content, list):
        parts: list[str] = []
        for part in content:
            if isinstance(part, dict):
                text = part.get("text", "")
                if text:
                    parts.append(text)
            elif isinstance(part, str) and part:
                parts.append(part)
        return "".join(parts)
    return ""


# ---------------------------------------------------------------------------
# Graph Nodes & Edges
# ---------------------------------------------------------------------------
async def task_agent_node(state: AgentState) -> dict:
    """Invoke the assistant LLM with grounded system context and conversation history."""
    task_messages = [SystemMessage(content=build_system_prompt()), *state["messages"]]
    response = await get_task_llm().ainvoke(task_messages)
    return {"messages": [response]}


def should_continue_task(state: AgentState) -> Literal["tool_executor", "__end__"]:
    """Route to tool_executor if the latest AI message requests tool calls."""
    last_msg = state["messages"][-1]
    if isinstance(last_msg, AIMessage) and getattr(last_msg, "tool_calls", None):
        return "tool_executor"
    return "__end__"


def build_graph(checkpointer=None):
    """Build and compile the async LangGraph agent."""
    workflow = StateGraph(AgentState)
    workflow.add_node("task_agent", task_agent_node)
    workflow.add_node("tool_executor", ToolNode(task_tools))
    workflow.set_entry_point("task_agent")

    workflow.add_conditional_edges(
        "task_agent",
        should_continue_task,
        {
            "tool_executor": "tool_executor",
            "__end__": END,
        },
    )
    workflow.add_edge("tool_executor", "task_agent")

    return workflow.compile(checkpointer=checkpointer)


# ---------------------------------------------------------------------------
# Checkpointer & Graph Lifecycle
# ---------------------------------------------------------------------------
_async_pool: Optional[AsyncConnectionPool] = None
_checkpointer: Any = None
graph: Any = None


def _is_windows_proactor_loop() -> bool:
    """Return True if running on Windows ProactorEventLoop (incompatible with psycopg async)."""
    if sys.platform != "win32":
        return False
    try:
        loop = asyncio.get_running_loop()
        return isinstance(loop, asyncio.ProactorEventLoop)
    except RuntimeError:
        return False


async def initialize_graph() -> None:
    """Initialize a single async LangGraph instance with PostgreSQL checkpointing."""
    global _async_pool, _checkpointer, graph

    if graph is not None:
        return

    if _is_windows_proactor_loop():
        print(
            "[WARN] ProactorEventLoop detected on Windows; psycopg async requires SelectorEventLoop. "
            "Run uvicorn with '--loop main:selector_loop_factory' for PostgreSQL persistence. "
            "Falling back to in-memory checkpointing."
        )
        _checkpointer = InMemorySaver()
        graph = build_graph(checkpointer=_checkpointer)
        return

    pool: Optional[AsyncConnectionPool] = None
    try:
        pool = AsyncConnectionPool(
            conninfo=DATABASE_URL_RAW,
            max_size=10,
            open=False,
            kwargs={
                "autocommit": True,
                "prepare_threshold": 0,
                "row_factory": dict_row,
            },
        )
        await pool.open(wait=True, timeout=5.0)
        checkpointer = AsyncPostgresSaver(pool)
        await checkpointer.setup()

        _async_pool = pool
        _checkpointer = checkpointer
        print("[OK] PostgreSQL async checkpointer initialized.")
    except Exception as e:
        if pool is not None:
            try:
                await pool.close()
            except Exception:
                pass
        print(f"[WARN] Could not initialize PostgreSQL async checkpointer: {e}")
        print("  Falling back to in-memory checkpointing.")
        _async_pool = None
        _checkpointer = InMemorySaver()

    graph = build_graph(checkpointer=_checkpointer)
    print("[OK] Async LangGraph compiled successfully.")


async def shutdown_graph() -> None:
    """Close the async PostgreSQL pool cleanly on shutdown."""
    global _async_pool, _checkpointer, graph

    if _async_pool is not None:
        try:
            await _async_pool.close()
        except Exception as e:
            print(f"[WARN] Error closing PostgreSQL pool: {e}")
    _async_pool = None
    _checkpointer = None
    graph = None


# ---------------------------------------------------------------------------
# Public Entry Points
# ---------------------------------------------------------------------------
async def run_agent(user_message: str, thread_id: str = "default") -> str:
    """Run the async agent graph for a single turn and return the final AI response."""
    if graph is None:
        await initialize_graph()

    config = {"configurable": {"thread_id": thread_id}}
    result = await graph.ainvoke(
        {"messages": [HumanMessage(content=user_message)]},
        config=config,
    )

    for msg in reversed(result["messages"]):
        if isinstance(msg, AIMessage) and msg.content:
            text = extract_text_content(msg.content)
            if text:
                return text

    return "I'm sorry, I couldn't process that. Please try again."


async def stream_agent(user_message: str, thread_id: str = "default") -> AsyncIterator[str]:
    """
    Async generator streaming the agent's final response token-by-token.
    Skips internal tool-call chunks.
    """
    if graph is None:
        await initialize_graph()

    config = {"configurable": {"thread_id": thread_id}}
    inputs = {"messages": [HumanMessage(content=user_message)]}

    token_count = 0
    final_fallback_text = ""

    async for event in graph.astream_events(inputs, config=config, version="v2"):
        kind = event.get("event")

        if kind == "on_chat_model_stream":
            chunk = event.get("data", {}).get("chunk")
            if chunk is None:
                continue
            if getattr(chunk, "tool_call_chunks", None) or getattr(chunk, "tool_calls", None):
                continue

            text = extract_text_content(chunk.content)
            if text:
                token_count += 1
                yield text

        elif kind == "on_chain_end" and event.get("name") == "task_agent":
            output = event.get("data", {}).get("output") or {}
            msgs = output.get("messages") if isinstance(output, dict) else None
            if msgs:
                last = msgs[-1]
                if isinstance(last, AIMessage) and not getattr(last, "tool_calls", None):
                    candidate = extract_text_content(last.content)
                    if candidate:
                        final_fallback_text = candidate

    if token_count == 0 and final_fallback_text:
        yield final_fallback_text


if __name__ == "__main__":
    async def _demo():
        await initialize_graph()
        print(await run_agent("hello"))
        print("---")
        print(await run_agent("Show me all my tasks"))
        await shutdown_graph()

    asyncio.run(_demo())
