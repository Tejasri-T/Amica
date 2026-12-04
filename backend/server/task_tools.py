"""
Amica — Task Management Tools
LangChain tool wrappers delegating to shared task helpers in database.py.
"""

from __future__ import annotations

import json
from typing import Optional

from langchain_core.tools import tool

from database import (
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


@tool
def add_task(
    title: str,
    description: str = "",
    due_date: Optional[str] = None,
    due_time: Optional[str] = None,
    duration_minutes: int = 60,
    priority: str = "medium",
) -> str:
    """Add a new task to the user's task list.

    Args:
        title: The name/title of the task.
        description: A detailed description of the task.
        due_date: Due date in YYYY-MM-DD format (e.g., '2026-10-15').
        due_time: Due time in HH:MM format using 24-hour clock (e.g., '14:30').
        duration_minutes: Estimated duration in minutes (default 60).
        priority: Priority level — 'low', 'medium', or 'high'.
    """
    try:
        task_dict, conflict = create_task_record(
            title=title,
            description=description,
            due_date=due_date,
            due_time=due_time,
            duration_minutes=duration_minutes,
            priority=priority,
        )
        if conflict:
            return (
                f"⚠ SCHEDULING CONFLICT DETECTED!\n{conflict}\n"
                f"The task '{title}' was NOT added. "
                f"Please suggest a different time to the user."
            )
        return f"✓ Task added successfully!\n{json.dumps(task_dict, indent=2)}"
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
    """
    try:
        task_dict, conflict, code = update_task_record(
            task_id=task_id,
            title=title,
            description=description,
            due_date=due_date,
            due_time=due_time,
            duration_minutes=duration_minutes,
            priority=priority,
            status=status,
        )
        if code == "invalid_id":
            return f"✗ Invalid task ID '{task_id}'."
        if code == "not_found":
            return f"✗ Task with ID '{task_id}' not found."
        if code == "conflict":
            return (
                f"⚠ SCHEDULING CONFLICT DETECTED!\n{conflict}\n"
                f"The update was NOT applied. Suggest a different time."
            )
        return f"✓ Task updated successfully!\n{json.dumps(task_dict, indent=2)}"
    except Exception as e:
        return f"✗ Error updating task: {str(e)}"


@tool
def complete_task(task_id: str) -> str:
    """Mark a task as completed.

    Args:
        task_id: The UUID of the task to mark as completed.
    """
    try:
        task_dict, code = complete_task_record(task_id)
        if code == "invalid_id":
            return f"✗ Invalid task ID '{task_id}'."
        if code == "not_found":
            return f"✗ Task with ID '{task_id}' not found."
        return f"✓ Task '{task_dict['title']}' marked as completed!"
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


task_tools = [add_task, get_tasks, update_task, complete_task, delete_task, check_conflicts]
