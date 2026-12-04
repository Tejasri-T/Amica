"""
Amica — AI-Powered Personal Life Assistant
Single async LangGraph agent for conversation and task management,
backed by PostgreSQL checkpointing (with in-memory fallback).
"""

from __future__ import annotations

import asyncio
import json
import re
import sys
from datetime import date, datetime, timedelta, timezone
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
    Task,
    TaskDependency,
    TaskStatus,
    get_db_session,
    get_memory_summary,
    list_memories,
    parse_uuid,
    resolve_timezone,
)
from llm_router import get_routed_chat_llm, get_router_registry
from memory_tools import current_user_id_var, get_scoped_user_id
from skills import (
    _ALLERGEN_SYNONYMS,
    _NUT_OR_PLANT_BUTTER_RE,
    _PLANT_MILK_RE,
    CORE_TOOLS,
    SKILL_REGISTRY,
    _extract_allergens_from_memory,
    _singularize_term,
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
    verification_result: Optional[dict[str, Any]]


# ---------------------------------------------------------------------------
# LLM Factory (lazy so imports don't fail without API key in tests)
# ---------------------------------------------------------------------------
_base_llm: Any = None


def get_base_llm():
    """Return the lazily-initialized unbound chat model (routed when enabled, else legacy Gemini)."""
    global _base_llm
    registry = get_router_registry()
    if _base_llm is None:
        if registry.is_roulette_enabled():
            _base_llm = get_routed_chat_llm(registry=registry)
        else:
            _base_llm = ChatGoogleGenerativeAI(model=GEMINI_MODEL)
    elif not isinstance(_base_llm, type(None)) and registry.is_roulette_enabled():
        from llm_router import RoutedChatModel

        if not isinstance(_base_llm, RoutedChatModel):
            _base_llm = get_routed_chat_llm(registry=registry)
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
    """Extract plain text from string or multipart list content across providers."""
    if isinstance(content, str):
        return content
    if isinstance(content, list):
        parts: list[str] = []
        for part in content:
            if isinstance(part, dict):
                text = part.get("text")
                if isinstance(text, str) and text:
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
        "verification_result": None,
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


_CONFIRMATION_PROMPT_RE = re.compile(
    r"\b(overlap|conflict|reschedul\w*|move|keep\s+both|would\s+you\s+like|"
    r"do\s+you\s+want|which\s+time|prefer|confirm|adjust)\b",
    re.IGNORECASE,
)

_ALLERGEN_NEGATION_PREFIX = (
    r"\b(?:no|without|avoid|avoiding|skip|skipping|free\s+of|exclude|excluding|"
    r"allergic\s+to|allergy\s+to|allergies\s+to|intolerant\s+to|intolerance\s+to)\s+(?:any\s+)?"
)


def _get_current_turn_messages(messages: Sequence[BaseMessage]) -> list[BaseMessage]:
    """Return messages belonging to the current turn (after the latest real user message)."""
    msg_list = list(messages or [])
    last_user_idx = -1
    for idx in range(len(msg_list) - 1, -1, -1):
        msg = msg_list[idx]
        if isinstance(msg, HumanMessage) and getattr(msg, "name", None) != "verify_plan":
            last_user_idx = idx
            break
    if last_user_idx == -1:
        return msg_list
    return msg_list[last_user_idx + 1 :]


def _extract_draft_response_text(turn_messages: Sequence[BaseMessage]) -> str:
    """Return the latest assistant draft text in the current turn."""
    for msg in reversed(turn_messages):
        if isinstance(msg, AIMessage):
            return extract_text_content(msg.content).strip()
    return ""


def _draft_requests_user_confirmation(draft_text: str) -> bool:
    """Return True when the assistant draft explicitly asks the user to resolve/confirm a conflict."""
    if not draft_text or "?" not in draft_text:
        return False
    return bool(_CONFIRMATION_PROMPT_RE.search(draft_text))


def _extract_affected_task_ids(turn_messages: Sequence[BaseMessage]) -> set[str]:
    """Collect task UUID strings touched by task write tools during the current turn."""
    affected: set[str] = set()
    for msg in turn_messages:
        if isinstance(msg, AIMessage):
            for tc in getattr(msg, "tool_calls", None) or []:
                if tc.get("name") in WRITE_TASK_TOOLS:
                    tid = (tc.get("args") or {}).get("task_id")
                    if tid and parse_uuid(str(tid)) is not None:
                        affected.add(str(parse_uuid(str(tid))))
        elif isinstance(msg, ToolMessage) and getattr(msg, "name", None) in WRITE_TASK_TOOLS:
            if getattr(msg, "status", None) == "error":
                continue
            text = extract_text_content(msg.content).strip()
            if not text.startswith("✓") or "\n" not in text:
                continue
            _, json_part = text.split("\n", 1)
            try:
                payload = json.loads(json_part)
            except Exception:
                continue
            if not isinstance(payload, dict):
                continue
            for candidate in (
                (payload.get("task") or {}).get("id")
                if isinstance(payload.get("task"), dict)
                else None,
                payload.get("id"),
                (payload.get("spawned_task") or {}).get("id")
                if isinstance(payload.get("spawned_task"), dict)
                else None,
            ):
                parsed = parse_uuid(str(candidate)) if candidate else None
                if parsed is not None:
                    affected.add(str(parsed))
    return affected


def _check_schedule_overlaps(
    session,
    today_local: date,
    affected_task_ids: set[str],
    mutated_state: bool,
    draft_text: str,
) -> list[dict[str, Any]]:
    """Detect overlapping time windows among today's or turn-affected scheduled open tasks."""
    scheduled_open = (
        session.query(Task)
        .filter(
            Task.status != TaskStatus.completed,
            Task.due_date.isnot(None),
            Task.due_time.isnot(None),
        )
        .order_by(Task.due_date.asc(), Task.due_time.asc(), Task.id.asc())
        .all()
    )
    if len(scheduled_open) < 2:
        return []

    affected_uuids = {
        uid for uid in (parse_uuid(tid) for tid in affected_task_ids) if uid is not None
    }
    if affected_uuids:
        affected_dates = {
            t.due_date for t in scheduled_open if t.id in affected_uuids and t.due_date is not None
        }
        target_dates = {today_local} | affected_dates
        candidates = [t for t in scheduled_open if t.due_date in target_dates]
    elif mutated_state:
        candidates = list(scheduled_open)
    else:
        candidates = [t for t in scheduled_open if t.due_date >= today_local]

    if len(candidates) < 2:
        return []

    intervals: list[tuple[datetime, datetime, Task]] = []
    for task in candidates:
        start_dt = datetime.combine(task.due_date, task.due_time)
        duration = max(1, int(task.duration_minutes)) if task.duration_minutes else 60
        end_dt = start_dt + timedelta(minutes=duration)
        intervals.append((start_dt, end_dt, task))

    intervals.sort(key=lambda item: (item[0], str(item[2].id)))
    needs_user_confirmation = _draft_requests_user_confirmation(draft_text)

    issues: list[dict[str, Any]] = []
    for i in range(len(intervals)):
        a_start, a_end, a_task = intervals[i]
        for j in range(i + 1, len(intervals)):
            b_start, b_end, b_task = intervals[j]
            if b_start >= a_end:
                break
            if a_start < b_end and b_start < a_end:
                overlap_start = max(a_start, b_start)
                overlap_end = min(a_end, b_end)
                issues.append(
                    {
                        "type": "schedule_overlap",
                        "task_ids": [str(a_task.id), str(b_task.id)],
                        "severity": "warning" if needs_user_confirmation else "error",
                        "requires_user_input": needs_user_confirmation,
                        "message": (
                            f"Tasks '{a_task.title}' and '{b_task.title}' overlap on "
                            f"{overlap_start.date().isoformat()} between "
                            f"{overlap_start.strftime('%H:%M')} and {overlap_end.strftime('%H:%M')}."
                        ),
                    }
                )
    return issues


def _check_dependency_schedule_order(session) -> list[dict[str, Any]]:
    """Flag scheduled tasks that start before an incomplete scheduled dependency ends."""
    edges = session.query(TaskDependency.task_id, TaskDependency.depends_on_task_id).all()
    if not edges:
        return []

    involved_ids = {tid for pair in edges for tid in pair}
    tasks_by_id = {
        t.id: t for t in session.query(Task).filter(Task.id.in_(involved_ids)).all()
    }

    issues: list[dict[str, Any]] = []
    for child_id, parent_id in sorted(edges, key=lambda pair: (str(pair[0]), str(pair[1]))):
        child = tasks_by_id.get(child_id)
        parent = tasks_by_id.get(parent_id)
        if child is None or parent is None:
            continue
        if child.status == TaskStatus.completed or parent.status == TaskStatus.completed:
            continue
        if parent.due_date is None or parent.due_time is None:
            continue

        parent_start = datetime.combine(parent.due_date, parent.due_time)
        parent_dur = max(1, int(parent.duration_minutes)) if parent.duration_minutes else 60
        parent_end = parent_start + timedelta(minutes=parent_dur)

        if child.due_date is not None and child.due_time is not None:
            child_start = datetime.combine(child.due_date, child.due_time)
            if child_start < parent_end:
                issues.append(
                    {
                        "type": "dependency_order",
                        "task_ids": [str(child.id), str(parent.id)],
                        "severity": "error",
                        "requires_user_input": False,
                        "message": (
                            f"Dependent task '{child.title}' "
                            f"({child_start.strftime('%Y-%m-%d %H:%M')}) starts before "
                            f"incomplete prerequisite '{parent.title}' ends "
                            f"({parent_end.strftime('%Y-%m-%d %H:%M')})."
                        ),
                    }
                )
        elif child.due_date is not None and child.due_date < parent.due_date:
            issues.append(
                {
                    "type": "dependency_order",
                    "task_ids": [str(child.id), str(parent.id)],
                    "severity": "error",
                    "requires_user_input": False,
                    "message": (
                        f"Dependent task '{child.title}' ({child.due_date.isoformat()}) is "
                        f"scheduled on an earlier date than incomplete prerequisite "
                        f"'{parent.title}' ({parent.due_date.isoformat()})."
                    ),
                }
            )
    return issues


def _parse_meal_tool_outputs(turn_messages: Sequence[BaseMessage]) -> list[dict[str, Any]]:
    """Extract structured dicts from validate_meal_ingredients ToolMessages in the turn."""
    outputs: list[dict[str, Any]] = []
    for msg in turn_messages:
        if (
            isinstance(msg, ToolMessage)
            and getattr(msg, "name", None) == "validate_meal_ingredients"
            and getattr(msg, "status", None) != "error"
        ):
            if isinstance(msg.content, dict):
                outputs.append(msg.content)
                continue
            raw_text = extract_text_content(msg.content).strip()
            if not raw_text:
                continue
            try:
                parsed = json.loads(raw_text)
                if isinstance(parsed, dict):
                    outputs.append(parsed)
            except Exception:
                continue
    return outputs


def _scan_draft_text_for_allergens(draft_text: str, allergen_terms: Sequence[str]) -> list[str]:
    """Scan draft response text for non-negated mentions of user allergens."""
    if not draft_text or not allergen_terms:
        return []

    expanded: list[tuple[str, str, list[str]]] = []
    all_stems: list[str] = []
    seen_all_stems: set[str] = set()
    for allergen in allergen_terms:
        allergen_stem = _singularize_term(allergen)
        candidates = [allergen, *_ALLERGEN_SYNONYMS.get(allergen_stem, ())]
        cand_stems: list[str] = []
        for candidate in candidates:
            cand_stem = _singularize_term(candidate)
            if cand_stem:
                cand_stems.append(cand_stem)
                if cand_stem not in seen_all_stems:
                    seen_all_stems.add(cand_stem)
                    all_stems.append(cand_stem)
        expanded.append((allergen, allergen_stem, cand_stems))

    if not all_stems:
        return []

    term_alt = "|".join(re.escape(s) + r"(?:e?s)?" for s in sorted(all_stems, key=len, reverse=True))
    text_clean = draft_text.lower()
    # Ignore negated/exclusion phrases such as "peanut-free", "avoid peanuts", "allergic to peanuts"
    text_clean = re.sub(rf"\b(?:{term_alt})(?:-\s*|\s+)free\b", " ", text_clean, flags=re.IGNORECASE)
    text_clean = re.sub(
        rf"{_ALLERGEN_NEGATION_PREFIX}(?:(?:{term_alt})(?:\s*(?:,|and|or)\s*)?)+",
        " ",
        text_clean,
        flags=re.IGNORECASE,
    )
    text_norm = re.sub(r"[^a-z0-9\s-]", " ", text_clean)
    text_norm = re.sub(r"\s+", " ", text_norm).strip()
    if not text_norm:
        return []

    matched: list[str] = []
    matched_stems: set[str] = set()
    for allergen, allergen_stem, cand_stems in expanded:
        for cand_stem in cand_stems:
            filtered = text_norm
            if cand_stem in ("milk", "dairy"):
                filtered = _PLANT_MILK_RE.sub(" ", filtered)
            if cand_stem in ("butter", "dairy", "milk"):
                filtered = _NUT_OR_PLANT_BUTTER_RE.sub(" ", filtered)
            if re.search(rf"\b{re.escape(cand_stem)}(?:e?s)?\b", filtered):
                if allergen_stem not in matched_stems:
                    matched_stems.add(allergen_stem)
                    matched.append(allergen)
                break
    return matched


def _check_allergen_guardrail(
    user_id: str,
    active_skills: Sequence[str],
    turn_messages: Sequence[BaseMessage],
    draft_text: str,
) -> list[dict[str, Any]]:
    """Verify nutrition allergen safety via structured tool outputs or draft-text fallback."""
    norm_skills = {str(s).strip().lower() for s in (active_skills or []) if s}
    if "nutrition" not in norm_skills:
        return []

    memories = list_memories(limit=500, user_id=user_id)
    allergen_terms: list[str] = []
    seen_stems: set[str] = set()
    for mem in memories:
        for term in _extract_allergens_from_memory(mem):
            stem = _singularize_term(term)
            if stem not in seen_stems:
                seen_stems.add(stem)
                allergen_terms.append(term)

    if not allergen_terms:
        return []

    meal_outputs = _parse_meal_tool_outputs(turn_messages)
    if meal_outputs:
        safe_outputs = [out for out in meal_outputs if out.get("safe") is True]
        unsafe_outputs = [out for out in meal_outputs if out.get("safe") is False]

        if not unsafe_outputs:
            return []

        # If a later safe meal was validated, only flag if an unsafe meal's allergen still
        # appears affirmatively in the draft response.
        if safe_outputs:
            last_safe_idx = max(
                idx for idx, out in enumerate(meal_outputs) if out.get("safe") is True
            )
            later_unsafe = [
                out
                for idx, out in enumerate(meal_outputs)
                if idx > last_safe_idx and out.get("safe") is False
            ]
            if not later_unsafe:
                flagged_terms: list[str] = []
                for out in unsafe_outputs:
                    flagged_terms.extend(str(a) for a in (out.get("matched_allergens") or []) if a)
                residual = _scan_draft_text_for_allergens(draft_text, flagged_terms)
                if not residual:
                    return []
                return [
                    {
                        "type": "allergen_conflict",
                        "task_ids": [],
                        "severity": "error",
                        "requires_user_input": False,
                        "message": (
                            f"Draft response still references flagged allergen(s): "
                            f"{', '.join(residual)}."
                        ),
                    }
                ]
            unsafe_outputs = later_unsafe

        flagged_meals: list[str] = []
        matched_all: list[str] = []
        for out in unsafe_outputs:
            meal_name = str(out.get("meal") or "unnamed meal").strip()
            if meal_name and meal_name not in flagged_meals:
                flagged_meals.append(meal_name)
            for alg in out.get("matched_allergens") or []:
                alg_str = str(alg).strip()
                if alg_str and alg_str not in matched_all:
                    matched_all.append(alg_str)

        return [
            {
                "type": "allergen_conflict",
                "task_ids": [],
                "severity": "error",
                "requires_user_input": False,
                "message": (
                    f"Meal validation flagged allergen conflict ({', '.join(matched_all) or 'unknown'}) "
                    f"for: {', '.join(flagged_meals)}."
                ),
            }
        ]

    # Fallback: scan draft response text only when no validate_meal_ingredients call occurred
    matched_in_draft = _scan_draft_text_for_allergens(draft_text, allergen_terms)
    if not matched_in_draft:
        return []
    return [
        {
            "type": "allergen_conflict",
            "task_ids": [],
            "severity": "error",
            "requires_user_input": False,
            "message": (
                f"Draft response mentions potential user allergen(s) "
                f"({', '.join(matched_in_draft)}) without calling validate_meal_ingredients."
            ),
        }
    ]


def evaluate_plan_verification(state: AgentState) -> dict[str, Any]:
    """Run deterministic DB and guardrail checks and return structured validation output."""
    user_id = _resolve_state_user_id(state)
    tz, _ = resolve_timezone(user_id=user_id)
    today_local = datetime.now(timezone.utc).astimezone(tz).date()

    turn_messages = _get_current_turn_messages(state.get("messages") or [])
    draft_text = _extract_draft_response_text(turn_messages)
    affected_task_ids = _extract_affected_task_ids(turn_messages)
    mutated_state = bool(state.get("mutated_state", False))

    issues: list[dict[str, Any]] = []
    with get_db_session() as session:
        issues.extend(
            _check_schedule_overlaps(
                session=session,
                today_local=today_local,
                affected_task_ids=affected_task_ids,
                mutated_state=mutated_state,
                draft_text=draft_text,
            )
        )
        issues.extend(_check_dependency_schedule_order(session))

    issues.extend(
        _check_allergen_guardrail(
            user_id=user_id,
            active_skills=state.get("active_skills") or [],
            turn_messages=turn_messages,
            draft_text=draft_text,
        )
    )

    return {
        "valid": len(issues) == 0,
        "issues": issues,
    }


def verify_plan(state: AgentState) -> dict[str, Any]:
    """Deterministic post-draft verification node (0 LLM calls) with bounded retry feedback."""
    validation_output = evaluate_plan_verification(state)
    issues = validation_output["issues"]
    current_attempts = int(state.get("verify_attempts", 0) or 0)

    if validation_output["valid"]:
        return {"verification_result": validation_output}

    if any(bool(issue.get("requires_user_input")) for issue in issues):
        return {"verification_result": validation_output}

    if current_attempts < 2:
        next_attempt = current_attempts + 1
        final_note = (
            " This is your final correction attempt (2/2); if an issue cannot be resolved "
            "with tools, explain the unresolved warning clearly to the user."
            if next_attempt >= 2
            else ""
        )
        feedback_msg = HumanMessage(
            content=(
                f"[VERIFICATION FAILED - Attempt {next_attempt}/2]\n"
                f"Deterministic verification detected issue(s) in the persisted schedule or draft:\n"
                f"{json.dumps(validation_output, indent=2)}\n\n"
                "Fix ONLY the affected step(s), task(s), or meal suggestion (do not re-run "
                "unrelated completed steps). If resolving a conflict requires moving an existing "
                f"appointment or user preference, ask the user for confirmation.{final_note}"
            ),
            name="verify_plan",
        )
        return {
            "verification_result": validation_output,
            "verify_attempts": next_attempt,
            "messages": [feedback_msg],
        }

    return {"verification_result": validation_output}


def should_continue(
    state: AgentState,
) -> Literal["tool_executor", "verify_plan", "__end__"]:
    """Route to tool_executor on tool calls, or verify_plan when planned/mutated and < 2 attempts."""
    last_msg = state["messages"][-1]
    if isinstance(last_msg, AIMessage) and getattr(last_msg, "tool_calls", None):
        return "tool_executor"
    workflow_mode = state.get("workflow_mode", "direct")
    mutated_state = bool(state.get("mutated_state", False))
    verify_attempts = int(state.get("verify_attempts", 0) or 0)
    if (workflow_mode == "planned" or mutated_state) and verify_attempts < 2:
        return "verify_plan"
    return "__end__"


def route_after_verify(state: AgentState) -> Literal["agent_node", "__end__"]:
    """Route back to agent_node on fixable failures, or END when valid/user-input/capped."""
    result = state.get("verification_result") or {}
    if result.get("valid", True):
        return "__end__"
    issues = result.get("issues") or []
    if any(bool(issue.get("requires_user_input")) for issue in issues):
        return "__end__"
    messages = state.get("messages") or []
    if messages:
        last_msg = messages[-1]
        if isinstance(last_msg, HumanMessage) and getattr(last_msg, "name", None) == "verify_plan":
            return "agent_node"
    return "__end__"


# Backward-compatible alias
should_continue_task = should_continue


def build_graph(checkpointer=None):
    """Build and compile the async LangGraph agent."""
    workflow = StateGraph(AgentState)
    workflow.add_node("prepare_context", prepare_context)
    workflow.add_node("agent_node", agent_node)
    workflow.add_node("tool_executor", tool_executor)
    workflow.add_node("verify_plan", verify_plan)

    workflow.set_entry_point("prepare_context")
    workflow.add_edge("prepare_context", "agent_node")
    workflow.add_conditional_edges(
        "agent_node",
        should_continue,
        {
            "tool_executor": "tool_executor",
            "verify_plan": "verify_plan",
            "__end__": END,
        },
    )
    workflow.add_edge("tool_executor", "agent_node")
    workflow.add_conditional_edges(
        "verify_plan",
        route_after_verify,
        {
            "agent_node": "agent_node",
            "__end__": END,
        },
    )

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
        if getattr(msg, "name", None) == "verify_plan":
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


async def clear_thread_history(thread_id: str) -> None:
    """Delete checkpointed conversation state for the given thread_id."""
    if graph is None:
        await initialize_graph()
    if _checkpointer is not None and hasattr(_checkpointer, "adelete_thread"):
        await _checkpointer.adelete_thread(thread_id)


if __name__ == "__main__":
    async def _demo():
        await initialize_graph()
        print(await run_agent("hello"))
        print("---")
        print(await run_agent("Show me all my tasks"))
        await shutdown_graph()

    asyncio.run(_demo())
