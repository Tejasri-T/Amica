"""
Amica — Task Management Tools
LangChain tool wrappers delegating to shared task helpers in database.py.
"""

from __future__ import annotations

import json
from datetime import datetime
from typing import Optional

from langchain_core.tools import tool

from database import (
    build_daily_snapshot,
    check_time_conflict,
    complete_task_record,
    create_task_record,
    delete_task_record,
    get_db_session,
    list_task_records,
    parse_due_date,
    parse_due_time,
    update_task_record,
)
from memory_tools import get_scoped_user_id


@tool
def add_task(
    title: str,
    description: str = "",
    due_date: Optional[str] = None,
    due_time: Optional[str] = None,
    duration_minutes: int = 60,
    priority: str = "medium",
    recurrence: str = "none",
    depends_on_ids: Optional[list[str]] = None,
) -> str:
    """Add a new task to the user's task list.

    Args:
        title: The name/title of the task.
        description: A detailed description of the task.
        due_date: Due date in YYYY-MM-DD format (e.g., '2026-10-15').
        due_time: Due time in HH:MM format using 24-hour clock (e.g., '14:30').
        duration_minutes: Estimated duration in minutes (default 60).
        priority: Priority level — 'low', 'medium', or 'high'.
        recurrence: Recurrence schedule — 'none', 'daily', 'weekly', or 'monthly'.
        depends_on_ids: Optional list of parent task UUIDs this task depends on.
    """
    try:
        task_dict, overlap_info = create_task_record(
            title=title,
            description=description,
            due_date=due_date,
            due_time=due_time,
            duration_minutes=duration_minutes,
            priority=priority,
            recurrence=recurrence,
            depends_on_ids=depends_on_ids,
        )
        payload = {
            "task": task_dict,
            "overlap_warning": overlap_info,
        }
        prefix = (
            "✓ Task added successfully! (⚠ Scheduling overlap warning)"
            if overlap_info.get("has_conflict")
            else "✓ Task added successfully!"
        )
        return f"{prefix}\n{json.dumps(payload, indent=2)}"
    except Exception as e:
        return f"✗ Error adding task: {str(e)}"


@tool
def get_tasks(
    status: Optional[str] = None,
    priority: Optional[str] = None,
    due_date: Optional[str] = None,
    upcoming_days: Optional[int] = None,
) -> str:
    """Retrieve tasks from the user's task list, optionally filtered.

    Args:
        status: Filter by status — 'pending', 'in_progress', or 'completed'.
        priority: Filter by priority — 'low', 'medium', or 'high'.
        due_date: Filter by specific due date in YYYY-MM-DD format.
        upcoming_days: Show tasks due within the next N days.
    """
    try:
        tasks = list_task_records(
            status=status,
            priority=priority,
            due_date=due_date,
            upcoming_days=upcoming_days,
        )
        if not tasks:
            return "No tasks found matching the given criteria."

        result = f"Found {len(tasks)} task(s):\n\n"
        for t in tasks:
            status_val = t["status"] or "pending"
            priority_val = t["priority"] or "medium"
            status_icon = (
                "✓" if status_val == "completed" else
                "▶" if status_val == "in_progress" else "○"
            )
            priority_icon = (
                "🔴" if priority_val == "high" else
                "🟡" if priority_val == "medium" else "🟢"
            )
            result += (
                f"{status_icon} {priority_icon} **{t['title']}**\n"
                f"   ID: {t['id']}\n"
                f"   Status: {status_val} | Priority: {priority_val}\n"
            )
            if t.get("description"):
                result += f"   Description: {t['description']}\n"
            if t.get("due_date"):
                time_str = t["due_time"] or "no time set"
                result += f"   Due: {t['due_date']} at {time_str}\n"
            if t.get("duration_minutes"):
                result += f"   Duration: {t['duration_minutes']} minutes\n"
            if t.get("recurrence") and t["recurrence"] != "none":
                result += f"   Recurrence: {t['recurrence']}\n"
            if t.get("depends_on_ids"):
                result += f"   Depends on: {', '.join(t['depends_on_ids'])}\n"
            result += "\n"

        return result
    except Exception as e:
        return f"✗ Error retrieving tasks: {str(e)}"


@tool
def update_task(
    task_id: str,
    title: Optional[str] = None,
    description: Optional[str] = None,
    due_date: Optional[str] = None,
    due_time: Optional[str] = None,
    duration_minutes: Optional[int] = None,
    priority: Optional[str] = None,
    status: Optional[str] = None,
    recurrence: Optional[str] = None,
    depends_on_ids: Optional[list[str]] = None,
) -> str:
    """Update an existing task's fields.

    Args:
        task_id: The UUID of the task to update.
        title: New title for the task.
        description: New description.
        due_date: New due date in YYYY-MM-DD format.
        due_time: New due time in HH:MM format.
        duration_minutes: New duration in minutes.
        priority: New priority — 'low', 'medium', or 'high'.
        status: New status — 'pending', 'in_progress', or 'completed'.
        recurrence: New recurrence — 'none', 'daily', 'weekly', or 'monthly'.
        depends_on_ids: Optional list of parent task UUIDs replacing existing dependencies.
    """
    try:
        task_dict, overlap_info, code = update_task_record(
            task_id=task_id,
            title=title,
            description=description,
            due_date=due_date,
            due_time=due_time,
            duration_minutes=duration_minutes,
            priority=priority,
            status=status,
            recurrence=recurrence,
            depends_on_ids=depends_on_ids,
        )
        if code == "invalid_id":
            return f"✗ Invalid task ID '{task_id}'."
        if code == "not_found":
            return f"✗ Task with ID '{task_id}' not found."
        payload = {
            "task": task_dict,
            "overlap_warning": overlap_info,
        }
        prefix = (
            "✓ Task updated successfully! (⚠ Scheduling overlap warning)"
            if overlap_info and overlap_info.get("has_conflict")
            else "✓ Task updated successfully!"
        )
        return f"{prefix}\n{json.dumps(payload, indent=2)}"
    except Exception as e:
        return f"✗ Error updating task: {str(e)}"


@tool
def complete_task(task_id: str, force: bool = False) -> str:
    """Mark a task as completed.

    Args:
        task_id: The UUID of the task to mark as completed.
        force: Set True only after user confirmation to override incomplete dependencies.
    """
    try:
        result, code = complete_task_record(
            task_id=task_id,
            force=force,
            user_id=get_scoped_user_id(),
        )
        if code == "invalid_id":
            return f"✗ Invalid task ID '{task_id}'."
        if code == "not_found":
            return f"✗ Task with ID '{task_id}' not found."
        if code == "blocked":
            blockers = result.get("blocking_tasks", []) if result else []
            blocker_list = ", ".join(
                f"'{b['title']}' ({b['id']}, {b['status']})" for b in blockers
            )
            return (
                f"✗ Task cannot be completed because prerequisite task(s) are incomplete: "
                f"{blocker_list}. Complete the prerequisite(s) first or pass force=True after "
                f"user confirmation."
            )
        if code == "already_completed":
            return (
                f"✓ Task '{result['title']}' is already completed.\n"
                f"{json.dumps(result, indent=2)}"
            )
        if result and result.get("spawned_task"):
            return (
                f"✓ Task '{result['title']}' marked as completed! "
                f"Next recurring occurrence scheduled.\n"
                f"{json.dumps(result, indent=2)}"
            )
        return f"✓ Task '{result['title']}' marked as completed!\n{json.dumps(result, indent=2)}"
    except Exception as e:
        return f"✗ Error completing task: {str(e)}"


@tool
def delete_task(task_id: str) -> str:
    """Delete a task from the task list.

    Args:
        task_id: The UUID of the task to delete.
    """
    try:
        title, code = delete_task_record(task_id)
        if code == "invalid_id":
            return f"✗ Invalid task ID '{task_id}'."
        if code == "not_found":
            return f"✗ Task with ID '{task_id}' not found."
        return f"✓ Task '{title}' has been deleted."
    except Exception as e:
        return f"✗ Error deleting task: {str(e)}"


@tool
def check_conflicts(
    due_date: str,
    due_time: str,
    duration_minutes: int = 60,
) -> str:
    """Check if a proposed time slot conflicts with existing tasks.

    Args:
        due_date: The date to check in YYYY-MM-DD format.
        due_time: The time to check in HH:MM format.
        duration_minutes: Duration of the proposed task in minutes.
    """
    try:
        parsed_date = parse_due_date(due_date)
        parsed_time = parse_due_time(due_time)
        if not parsed_date or not parsed_time:
            return "✗ Both due_date (YYYY-MM-DD) and due_time (HH:MM) are required."

        with get_db_session() as session:
            conflict = check_time_conflict(session, parsed_date, parsed_time, duration_minutes)

        if conflict:
            return f"⚠ CONFLICT FOUND:\n{conflict}"
        return (
            f"✓ No conflicts! The time slot {due_date} at {due_time} "
            f"({duration_minutes} min) is available."
        )
    except Exception as e:
        return f"✗ Error checking conflicts: {str(e)}"


def get_daily_snapshot(
    user_id: str = "default_user",
    tz_name: str = "Asia/Kolkata",
    now_utc: Optional[datetime] = None,
) -> str:
    """Return a compact summary of today's tasks, overdue items, blocked dependencies, and scheduled minutes."""
    return build_daily_snapshot(user_id=user_id, tz_name=tz_name, now_utc=now_utc)


task_tools = [add_task, get_tasks, update_task, complete_task, delete_task, check_conflicts]
