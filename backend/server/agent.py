"""
Amica — AI-Powered Personal Life Assistant
Single async LangGraph agent for conversation and task management,
backed by PostgreSQL checkpointing (with in-memory fallback).
"""

from __future__ import annotations

import asyncio
import sys
from datetime import datetime, timezone
from typing import Annotated, Any, AsyncIterator, Literal, Optional, Sequence, TypedDict

from langchain_core.messages import (
    AIMessage,
    BaseMessage,
    HumanMessage,
    SystemMessage,
    ToolMessage,
)
from langchain_core.runnables import RunnableConfig, ensure_config
from langchain_core.tools import BaseTool
from langchain_google_genai import ChatGoogleGenerativeAI
from langgraph.checkpoint.memory import InMemorySaver
from langgraph.checkpoint.postgres.aio import AsyncPostgresSaver
from langgraph.graph import END, StateGraph
from langgraph.graph.message import add_messages
from langgraph.prebuilt import ToolNode
from langgraph.runtime import Runtime
from langgraph.types import Command
from psycopg.rows import dict_row
from psycopg_pool import AsyncConnectionPool

from database import (
    DATABASE_URL_RAW,
    GEMINI_MODEL,
    get_memory_summary,
    resolve_timezone,
)
from memory_tools import current_user_id_var, get_scoped_user_id
from skills import (
    CORE_TOOLS,
    SKILL_REGISTRY,
    get_skill_instructions,
    get_tools_for_skills,
)
from task_tools import get_daily_snapshot

WRITE_TASK_TOOLS: frozenset[str] = frozenset(
    {"add_task", "update_task", "complete_task", "delete_task"}
)


def _dedupe_tools(tools: Sequence[BaseTool]) -> list[BaseTool]:
    """Deduplicate BaseTool instances by tool name while preserving order."""
    deduped: list[BaseTool] = []
    seen_names: set[str] = set()
    for tool_obj in tools:
        name = getattr(tool_obj, "name", None) or str(id(tool_obj))
        if name not in seen_names:
            seen_names.add(name)
            deduped.append(tool_obj)
    return deduped


def get_bound_tools(active_skills: Sequence[str] = ()) -> list[BaseTool]:
    """Return CORE_TOOLS plus deduplicated tools for active skills."""
    return _dedupe_tools([*CORE_TOOLS, *get_tools_for_skills(list(active_skills or []))])


def _get_all_registered_tools() -> list[BaseTool]:
    """Return all core and skill-registry tools for execution in ToolNode."""
    skill_tools: list[BaseTool] = []
    for skill in SKILL_REGISTRY.values():
        skill_tools.extend(skill["tools"])
    return _dedupe_tools([*CORE_TOOLS, *skill_tools])


all_tools: list[BaseTool] = _get_all_registered_tools()


# ---------------------------------------------------------------------------
# State Schema
# ---------------------------------------------------------------------------
class AgentState(TypedDict):
    """State carrying conversation messages and per-turn execution state."""

    messages: Annotated[Sequence[BaseMessage], add_messages]
    user_id: str
    context_summary: str
    active_skills: list[str]
    workflow_mode: Literal["direct", "planned"]
    plan_steps: list[dict]
    mutated_state: bool
    verify_attempts: int


# ---------------------------------------------------------------------------
# LLM Factory (lazy so imports don't fail without API key in tests)
# ---------------------------------------------------------------------------
_base_llm: Any = None


def get_base_llm():
    """Return the lazily-initialized unbound Gemini chat model instance."""
    global _base_llm
    if _base_llm is None:
        _base_llm = ChatGoogleGenerativeAI(model=GEMINI_MODEL)
    return _base_llm


def get_task_llm(tools: Optional[Sequence[BaseTool]] = None):
    """Return the Gemini chat model dynamically bound with the provided tools."""
    tools_to_bind = list(tools) if tools is not None else list(CORE_TOOLS)
    return get_base_llm().bind_tools(tools_to_bind)


# ---------------------------------------------------------------------------
# System Prompt & Context Summary
# ---------------------------------------------------------------------------
AMICA_SYSTEM_PROMPT_TEMPLATE = """You are Amica, a friendly and capable AI-powered personal life assistant. You help users with general conversation, advice, planning, answering questions, and managing their tasks and schedules.

{context_block}

Be warm, concise, and helpful. Use a natural, conversational tone.

You can assist users with everyday life tasks, organize their schedules, provide useful suggestions, and help them stay productive.

TASK AND SCHEDULE MANAGEMENT:

You have access to the following task tools:
- add_task: Create a new task with title, description, due_date, due_time, duration_minutes, priority, recurrence, and depends_on_ids.
- get_tasks: Retrieve or list tasks with optional filters such as status, priority, due_date, and upcoming_days.
- update_task: Update fields of an existing task by ID.
- complete_task: Mark a task as completed by ID.
- delete_task: Remove a task by ID.
- check_conflicts: Check whether a time slot is available without creating a task.

PERSONAL MEMORY AND CONTEXT:

You have access to the following memory tools:
- save_memory: Explicitly save or update a durable user fact (categories: preference, lifestyle, wardrobe, health, nutrition, routine, goal, fact) with a concise snake_case key.
- recall_memories: Search stored long-term memories by keyword or category when you need details beyond the summary above.
- forget_memory: Delete a stored memory by UUID or key when the user asks you to forget or remove it.

DYNAMIC SKILLS AND EXECUTION PLANNING:

You have access to the following workflow tools:
- activate_skill: Activate on-demand domain skills for the current turn when needed (`lifestyle`, `nutrition`, `planner`). You may call this mid-turn if additional domain guidance or tools become relevant.
- set_execution_plan: Switch to planned mode with structured steps (`id`, `description`, `status` where `status` is `'pending'` or `'completed'`) for multi-step or cross-domain requests.

When `workflow_mode == "planned"`:
1. Update step statuses (`pending` -> `completed`) via `set_execution_plan` as work progresses.
2. If a tool fails, returns a conflict warning, or reveals a new domain need, activate additional skills mid-turn via `activate_skill` and replan via `set_execution_plan` while preserving already-`completed` step IDs (never re-run completed write operations).

RULES FOR LONG-TERM MEMORY:
1. Personalize responses naturally using the Known User Context above without awkwardly repeating everything back.
2. When the user shares new explicit durable personal info (preferences, routines, goals, wardrobe, nutrition, lifestyle, facts), call save_memory.
3. When the user updates or contradicts an existing memory, call save_memory with the existing key to overwrite it cleanly instead of creating a duplicate.
4. For sensitive or health-related facts (e.g., medical conditions, medications, allergies) or uncertain/tentative preferences, ask the user for confirmation before calling save_memory unless they are explicitly instructing you to remember it.
5. When the user asks you to forget or delete a stored fact, call forget_memory.

RULES FOR TASK MANAGEMENT:

1. When adding or updating a scheduled task, call add_task or update_task directly (they check for time-slot overlaps and return warnings when applicable). Use check_conflicts when the user asks to check availability without creating or modifying a task.
2. When the user asks to view or list tasks, use get_tasks with the appropriate filters.
3. Parse natural language dates and times relative to the current local date/time above into the required formats:
   - Date: YYYY-MM-DD
   - Time: HH:MM (24-hour format)
4. After performing an action, clearly summarize the result for the user.
5. If a scheduling overlap is detected, inform the user and suggest alternative available times.
6. Be proactive. If the user expresses an intention to complete something by a deadline, such as "I need to finish my report by Friday," create a task using the appropriate deadline.
7. Ask concise clarifying questions when essential details are missing or ambiguous. Do not make up task details.
8. Use the appropriate task tool whenever an action is required. Never claim to have created, updated, completed, or deleted a task unless the corresponding tool action succeeds.
9. Respect the user's existing schedule when suggesting new tasks or alternative times.
10. For general questions, conversation, advice, and planning that do not require task actions, respond directly without unnecessarily invoking task tools.

Your overall goal is to act as a reliable personal life assistant who helps users organize their responsibilities, manage their time, and make everyday life easier while maintaining a friendly and supportive conversational experience.{skill_instructions_block}{plan_steps_block}"""


def build_context_summary(
    user_id: str = "default_user",
    now: Optional[datetime] = None,
    memory_summary: Optional[str] = None,
    daily_snapshot: Optional[str] = None,
    tz_name: Optional[str] = None,
) -> str:
    """Build deterministic context summary from local time, memory snapshot, and daily task snapshot."""
    scoped_user_id = (user_id or "default_user").strip() or "default_user"
    tz, resolved_tz = resolve_timezone(tz_name=tz_name, user_id=scoped_user_id)

    if now is not None:
        now_local = now.astimezone(tz) if now.tzinfo is not None else now
        now_utc = (
            now.astimezone(timezone.utc)
            if now.tzinfo is not None
            else now.replace(tzinfo=tz).astimezone(timezone.utc)
        )
    else:
        now_utc = datetime.now(timezone.utc)
        now_local = now_utc.astimezone(tz)

    current_dt = now_local.strftime("%A, %Y-%m-%d %H:%M %Z").strip()
    if memory_summary is None:
        memory_summary = get_memory_summary(user_id=scoped_user_id, max_chars=1500)
    memory_block = (
        memory_summary.strip()
        if memory_summary and memory_summary.strip()
        else "(No saved personal memories yet.)"
    )
    if daily_snapshot is None:
        daily_snapshot = get_daily_snapshot(
            user_id=scoped_user_id,
            tz_name=resolved_tz,
            now_utc=now_utc,
        )

    return (
        f"Current local date and time: {current_dt} ({resolved_tz})\n\n"
        f"Known User Context:\n{memory_block}\n\n"
        f"{daily_snapshot}"
    )


def _format_plan_steps_block(
    workflow_mode: Literal["direct", "planned"] = "direct",
    plan_steps: Optional[Sequence[dict[str, Any]]] = None,
) -> str:
    """Format active execution plan steps for injection when workflow_mode == 'planned'."""
    if workflow_mode != "planned" or not plan_steps:
        return ""

    lines: list[str] = ["CURRENT EXECUTION PLAN (workflow_mode=planned):"]
    for step in plan_steps:
        if not isinstance(step, dict):
            continue
        step_id = str(step.get("id") or "").strip()
        status = str(step.get("status") or "pending").strip()
        description = str(step.get("description") or "").strip()
        if step_id or description:
            lines.append(f"- [{status}] {step_id}: {description}")

    if len(lines) == 1:
        return ""

    lines.append(
        "Update step statuses (pending -> completed) via set_execution_plan as work progresses, "
        "and preserve already-completed step IDs without re-running completed write operations."
    )
    return "\n\n" + "\n".join(lines)


def build_system_prompt(
    now: Optional[datetime] = None,
    memory_summary: str = "",
    context_summary: Optional[str] = None,
    active_skills: Optional[Sequence[str]] = None,
    workflow_mode: Literal["direct", "planned"] = "direct",
    plan_steps: Optional[Sequence[dict[str, Any]]] = None,
) -> str:
    """Render the system prompt from base prompt, context summary, active skills, and execution plan."""
    if context_summary is not None and context_summary.strip():
        context_block = context_summary.strip()
    else:
        current = (now or datetime.now().astimezone()).strftime("%A, %Y-%m-%d %H:%M %Z").strip()
        if memory_summary and memory_summary.strip():
            memory_context_block = f"Known User Context:\n{memory_summary.strip()}"
        else:
            memory_context_block = "Known User Context:\n(No saved personal memories yet.)"
        context_block = f"Current local date and time: {current}\n\n{memory_context_block}"

    skill_instructions = get_skill_instructions(list(active_skills or []))
    skill_instructions_block = (
        f"\n\nACTIVE SKILL INSTRUCTIONS:\n{skill_instructions}"
        if skill_instructions
        else ""
    )
    plan_steps_block = _format_plan_steps_block(
        workflow_mode=workflow_mode,
        plan_steps=plan_steps,
    )

    return AMICA_SYSTEM_PROMPT_TEMPLATE.format(
        context_block=context_block,
        skill_instructions_block=skill_instructions_block,
        plan_steps_block=plan_steps_block,
    )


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
_tool_node = ToolNode(all_tools)


def _resolve_state_user_id(state: AgentState) -> str:
    """Resolve user_id from state or active request ContextVar."""
    return (
        str(state.get("user_id") or "").strip()
        or get_scoped_user_id()
        or "default_user"
    )


def prepare_context(state: AgentState) -> dict[str, Any]:
    """Deterministic pre-turn node: reset per-turn state and build context_summary (0 LLM calls)."""
    user_id = _resolve_state_user_id(state)
    context_summary = build_context_summary(user_id=user_id)
    return {
        "user_id": user_id,
        "context_summary": context_summary,
        "active_skills": [],
        "workflow_mode": "direct",
        "plan_steps": [],
        "mutated_state": False,
        "verify_attempts": 0,
    }


async def agent_node(state: AgentState) -> dict[str, Any]:
    """Invoke the assistant LLM with dynamic prompt assembly and skill-scoped tool binding."""
    user_id = _resolve_state_user_id(state)
    active_skills = list(state.get("active_skills") or [])
    workflow_mode: Literal["direct", "planned"] = (
        "planned" if state.get("workflow_mode") == "planned" else "direct"
    )
    plan_steps = list(state.get("plan_steps") or [])
    context_summary = state.get("context_summary")
    if not context_summary or not str(context_summary).strip():
        context_summary = build_context_summary(user_id=user_id)

    system_prompt = build_system_prompt(
        context_summary=context_summary,
        active_skills=active_skills,
        workflow_mode=workflow_mode,
        plan_steps=plan_steps,
    )
    bound_tools = get_bound_tools(active_skills)
    llm = get_task_llm(tools=bound_tools)

    agent_messages = [
        SystemMessage(content=system_prompt),
        *state["messages"],
    ]
    response = await llm.ainvoke(agent_messages)
    return {"messages": [response]}


# Backward-compatible alias for earlier callers/tests
task_agent_node = agent_node


def _did_write_tool_succeed(msg: Any) -> bool:
    """Return True if a ToolMessage represents a successful task write mutation."""
    if not isinstance(msg, ToolMessage):
        return False
    if getattr(msg, "name", None) not in WRITE_TASK_TOOLS:
        return False
    if getattr(msg, "status", None) == "error":
        return False
    return extract_text_content(msg.content).strip().startswith("✓")


def _extract_tool_messages_from_result(result: Any) -> list[ToolMessage]:
    """Collect ToolMessages from dict, Command, or mixed list outputs returned by ToolNode."""
    collected: list[ToolMessage] = []
    if isinstance(result, dict):
        for m in result.get("messages") or []:
            if isinstance(m, ToolMessage):
                collected.append(m)
    elif isinstance(result, Command):
        if isinstance(result.update, dict):
            for m in result.update.get("messages") or []:
                if isinstance(m, ToolMessage):
                    collected.append(m)
    elif isinstance(result, list):
        for item in result:
            collected.extend(_extract_tool_messages_from_result(item))
    return collected


async def tool_executor(
    state: AgentState,
    config: Optional[RunnableConfig] = None,
) -> Any:
    """Execute tool calls supporting Command outputs and tracking task write mutations."""
    user_id = _resolve_state_user_id(state)
    token = current_user_id_var.set(user_id)
    try:
        resolved_config = ensure_config(config)
        configurable = resolved_config.get("configurable") or {}
        if "__pregel_runtime" in configurable:
            result = await _tool_node.ainvoke(state, resolved_config)
        else:
            result = await _tool_node._afunc(state, resolved_config, Runtime())
    finally:
        current_user_id_var.reset(token)

    tool_messages = _extract_tool_messages_from_result(result)
    did_mutate = any(_did_write_tool_succeed(msg) for msg in tool_messages)
    if not did_mutate:
        return result

    if isinstance(result, dict):
        result["mutated_state"] = True
        return result
    if isinstance(result, list):
        return [*result, {"mutated_state": True}]
    if isinstance(result, Command):
        return [result, {"mutated_state": True}]
    return result


def should_continue(state: AgentState) -> Literal["tool_executor", "__end__"]:
    """Route to tool_executor if the latest AI message requests tool calls."""
    last_msg = state["messages"][-1]
    if isinstance(last_msg, AIMessage) and getattr(last_msg, "tool_calls", None):
        return "tool_executor"
    return "__end__"


# Backward-compatible alias
should_continue_task = should_continue


def build_graph(checkpointer=None):
    """Build and compile the async LangGraph agent."""
    workflow = StateGraph(AgentState)
    workflow.add_node("prepare_context", prepare_context)
    workflow.add_node("agent_node", agent_node)
    workflow.add_node("tool_executor", tool_executor)

    workflow.set_entry_point("prepare_context")
    workflow.add_edge("prepare_context", "agent_node")
    workflow.add_conditional_edges(
        "agent_node",
        should_continue,
        {
            "tool_executor": "tool_executor",
            "__end__": END,
        },
    )
    workflow.add_edge("tool_executor", "agent_node")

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
async def run_agent(
    user_message: str,
    thread_id: str = "default",
    user_id: Optional[str] = None,
) -> str:
    """Run the async agent graph for a single turn and return the final AI response."""
    if graph is None:
        await initialize_graph()

    token = current_user_id_var.set(user_id) if user_id is not None else None
    try:
        config = {"configurable": {"thread_id": thread_id}}
        result = await graph.ainvoke(
            {
                "messages": [HumanMessage(content=user_message)],
                "user_id": get_scoped_user_id(),
            },
            config=config,
        )

        for msg in reversed(result["messages"]):
            if isinstance(msg, AIMessage) and msg.content:
                text = extract_text_content(msg.content)
                if text:
                    return text

        return "I'm sorry, I couldn't process that. Please try again."
    finally:
        if token is not None:
            current_user_id_var.reset(token)


async def stream_agent(
    user_message: str,
    thread_id: str = "default",
    user_id: Optional[str] = None,
) -> AsyncIterator[str]:
    """
    Async generator streaming the agent's final response token-by-token.
    Skips internal tool-call chunks.
    """
    if graph is None:
        await initialize_graph()

    token = current_user_id_var.set(user_id) if user_id is not None else None
    try:
        config = {"configurable": {"thread_id": thread_id}}
        inputs = {
            "messages": [HumanMessage(content=user_message)],
            "user_id": get_scoped_user_id(),
        }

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

            elif kind == "on_chain_end" and event.get("name") in ("agent_node", "task_agent"):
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
    finally:
        if token is not None:
            current_user_id_var.reset(token)


async def get_thread_history(thread_id: str) -> list[dict[str, str]]:
    """Return ordered {role, content} chat messages from the LangGraph checkpoint."""
    if graph is None:
        await initialize_graph()
    if graph is None:
        return []

    state = await graph.aget_state({"configurable": {"thread_id": thread_id}})
    values = getattr(state, "values", None) if state is not None else None
    raw_messages = values.get("messages", []) if isinstance(values, dict) else []

    history: list[dict[str, str]] = []
    for msg in raw_messages:
        if isinstance(msg, ToolMessage):
            continue
        if isinstance(msg, HumanMessage):
            text = extract_text_content(msg.content).strip()
            if text:
                history.append({"role": "user", "content": text})
        elif isinstance(msg, AIMessage):
            text = extract_text_content(msg.content).strip()
            has_tool_calls = bool(getattr(msg, "tool_calls", None))
            if has_tool_calls and not text:
                continue
            if text:
                history.append({"role": "assistant", "content": text})

    return history


if __name__ == "__main__":
    async def _demo():
        await initialize_graph()
        print(await run_agent("hello"))
        print("---")
        print(await run_agent("Show me all my tasks"))
        await shutdown_graph()

    asyncio.run(_demo())
