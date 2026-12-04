"""
Amica — Database Layer & Shared Task Operations
Centralized configuration, SQLAlchemy models, session management,
and shared task helpers used by both REST endpoints and AI tools.
"""

from __future__ import annotations

import enum
import os
import uuid
from contextlib import contextmanager
from datetime import date, datetime, time, timedelta, timezone
from typing import Optional

from dotenv import load_dotenv
from sqlalchemy import (
    Column,
    Date,
    DateTime,
    Enum as SAEnum,
    Integer,
    String,
    Text,
    Time,
    Uuid,
    and_,
    create_engine,
    text,
)
from sqlalchemy.orm import Session, declarative_base, sessionmaker

load_dotenv()

# ---------------------------------------------------------------------------
# Configuration
# ---------------------------------------------------------------------------
DATABASE_URL = os.getenv(
    "DATABASE_URL",
    "postgresql+psycopg://amica:amica_secret@localhost:5433/amica_db",
)

# Connection string for LangGraph checkpointer (raw postgresql:// format)
DATABASE_URL_RAW = os.getenv(
    "DATABASE_URL_RAW",
    "postgresql://amica:amica_secret@localhost:5433/amica_db",
)

GEMINI_MODEL = os.getenv("GEMINI_MODEL", "gemini-3.5-flash-lite")

ALLOWED_ORIGINS = [
    origin.strip()
    for origin in os.getenv(
        "ALLOWED_ORIGINS",
        "http://localhost:5173,http://127.0.0.1:5173",
    ).split(",")
    if origin.strip()
]

# ---------------------------------------------------------------------------
# Engine & Session
# ---------------------------------------------------------------------------
engine = create_engine(DATABASE_URL, pool_pre_ping=True, pool_size=10)
SessionLocal = sessionmaker(bind=engine, autocommit=False, autoflush=False)

Base = declarative_base()


def utcnow() -> datetime:
    """Return current UTC timestamp (naive UTC for TIMESTAMP WITHOUT TIME ZONE)."""
    return datetime.now(timezone.utc).replace(tzinfo=None)


# ---------------------------------------------------------------------------
# Enums
# ---------------------------------------------------------------------------
class TaskPriority(str, enum.Enum):
    low = "low"
    medium = "medium"
    high = "high"


class TaskStatus(str, enum.Enum):
    pending = "pending"
    in_progress = "in_progress"
    completed = "completed"


# ---------------------------------------------------------------------------
# Models
# ---------------------------------------------------------------------------
class Task(Base):
    """Task model — stores user tasks with scheduling info."""

    __tablename__ = "tasks"

    id = Column(Uuid(as_uuid=True), primary_key=True, default=uuid.uuid4)
    title = Column(String(255), nullable=False)
    description = Column(Text, nullable=True)
    due_date = Column(Date, nullable=True)
    due_time = Column(Time, nullable=True)
    duration_minutes = Column(Integer, nullable=True, default=60)
    priority = Column(
        SAEnum(TaskPriority, name="task_priority", create_constraint=True),
        nullable=False,
        default=TaskPriority.medium,
    )
    status = Column(
        SAEnum(TaskStatus, name="task_status", create_constraint=True),
        nullable=False,
        default=TaskStatus.pending,
    )
    created_at = Column(DateTime, default=utcnow)
    updated_at = Column(DateTime, default=utcnow, onupdate=utcnow)

    def to_dict(self) -> dict:
        """Convert task to a dictionary for serialization."""
        return {
            "id": str(self.id),
            "title": self.title,
            "description": self.description,
            "due_date": self.due_date.isoformat() if self.due_date else None,
            "due_time": self.due_time.isoformat() if self.due_time else None,
            "duration_minutes": (
                str(self.duration_minutes) if self.duration_minutes is not None else None
            ),
            "priority": self.priority.value if self.priority else None,
            "status": self.status.value if self.status else None,
            "created_at": self.created_at.isoformat() if self.created_at else None,
            "updated_at": self.updated_at.isoformat() if self.updated_at else None,
        }

    def __repr__(self) -> str:
        return f"<Task(id={self.id}, title='{self.title}', status='{self.status}')>"


# ---------------------------------------------------------------------------
# Database Initialization & Session Context
# ---------------------------------------------------------------------------
def init_db() -> None:
    """Create all tables if they don't exist and apply safe column upgrades."""
    Base.metadata.create_all(bind=engine)
    _migrate_duration_column_if_needed()
    print("[OK] Database tables created/verified.")


def _migrate_duration_column_if_needed() -> None:
    """Upgrade legacy VARCHAR tasks.duration_minutes to INTEGER on PostgreSQL."""
    if engine.dialect.name != "postgresql":
        return

    with engine.begin() as conn:
        data_type = conn.execute(
            text(
                """
                SELECT data_type
                FROM information_schema.columns
                WHERE table_name = 'tasks' AND column_name = 'duration_minutes'
                """
            )
        ).scalar()

        if data_type and data_type != "integer":
            conn.execute(
                text(
                    """
                    ALTER TABLE tasks
                    ALTER COLUMN duration_minutes TYPE INTEGER
                    USING COALESCE(
                        NULLIF(regexp_replace(duration_minutes, '[^0-9]', '', 'g'), ''),
                        '60'
                    )::integer
                    """
                )
            )


@contextmanager
def get_db_session():
    """Context manager for database sessions with auto-commit/rollback."""
    session: Session = SessionLocal()
    try:
        yield session
        session.commit()
    except Exception:
        session.rollback()
        raise
    finally:
        session.close()


# ---------------------------------------------------------------------------
# Validation & Parsing Helpers
# ---------------------------------------------------------------------------
def parse_uuid(value: str) -> Optional[uuid.UUID]:
    """Parse a UUID string, returning None if invalid."""
    try:
        return uuid.UUID(str(value))
    except (ValueError, TypeError, AttributeError):
        return None


def parse_due_date(value: Optional[str]) -> Optional[date]:
    """Parse YYYY-MM-DD date string."""
    return datetime.strptime(value, "%Y-%m-%d").date() if value else None


def parse_due_time(value: Optional[str]) -> Optional[time]:
    """Parse HH:MM 24-hour time string."""
    return datetime.strptime(value, "%H:%M").time() if value else None


def parse_priority(value: Optional[str], default: TaskPriority = TaskPriority.medium) -> TaskPriority:
    """Parse TaskPriority enum safely, falling back to default."""
    if not value:
        return default
    try:
        return TaskPriority(value.lower())
    except ValueError:
        return default


# ---------------------------------------------------------------------------
# Shared Task Helpers
# ---------------------------------------------------------------------------
def check_time_conflict(
    session: Session,
    check_date: date,
    check_time: time,
    duration_minutes: int,
    exclude_id: Optional[uuid.UUID] = None,
) -> Optional[str]:
    """
    Check if a proposed time slot overlaps with any non-completed task on the same date.
    Uses the caller's active SQLAlchemy session.
    """
    proposed_start = datetime.combine(check_date, check_time)
    proposed_end = proposed_start + timedelta(minutes=duration_minutes)

    query = session.query(Task).filter(
        and_(
            Task.due_date == check_date,
            Task.due_time.isnot(None),
            Task.status != TaskStatus.completed,
        )
    )
    if exclude_id is not None:
        query = query.filter(Task.id != exclude_id)

    conflicts = []
    for t in query.all():
        task_start = datetime.combine(t.due_date, t.due_time)
        task_duration = int(t.duration_minutes) if t.duration_minutes else 60
        task_end = task_start + timedelta(minutes=task_duration)

        if proposed_start < task_end and task_start < proposed_end:
            conflicts.append(
                f"  • '{t.title}' ({t.due_time.strftime('%H:%M')}"
                f"–{task_end.strftime('%H:%M')}, {task_duration}min)"
            )

    if conflicts:
        return (
            f"Time slot {check_time.strftime('%H:%M')}"
            f"–{proposed_end.strftime('%H:%M')} "
            f"conflicts with:\n" + "\n".join(conflicts)
        )
    return None


def create_task_record(
    title: str,
    description: str = "",
    due_date: Optional[str] = None,
    due_time: Optional[str] = None,
    duration_minutes: int = 60,
    priority: str = "medium",
) -> tuple[Optional[dict], Optional[str]]:
    """Create a task if no scheduling conflict exists. Returns (task_dict, conflict_msg)."""
    parsed_date = parse_due_date(due_date)
    parsed_time = parse_due_time(due_time)
    task_priority = parse_priority(priority)
    duration = max(1, int(duration_minutes))

    with get_db_session() as session:
        if parsed_date and parsed_time:
            conflict = check_time_conflict(session, parsed_date, parsed_time, duration)
            if conflict:
                return None, conflict

        new_task = Task(
            title=title,
            description=description,
            due_date=parsed_date,
            due_time=parsed_time,
            duration_minutes=duration,
            priority=task_priority,
            status=TaskStatus.pending,
        )
        session.add(new_task)
        session.flush()
        return new_task.to_dict(), None


def list_task_records(
    status: Optional[str] = None,
    priority: Optional[str] = None,
    due_date: Optional[str] = None,
    upcoming_days: Optional[int] = None,
    exclude_completed: bool = False,
    scheduled_only: bool = False,
    order_by_created_desc: bool = False,
) -> list[dict]:
    """Query tasks with optional filters and return serialized task dicts."""
    with get_db_session() as session:
        query = session.query(Task)

        if exclude_completed:
            query = query.filter(Task.status != TaskStatus.completed)

        if scheduled_only:
            query = query.filter(Task.due_date.isnot(None))

        if status:
            try:
                query = query.filter(Task.status == TaskStatus(status.lower()))
            except ValueError:
                pass

        if priority:
            try:
                query = query.filter(Task.priority == TaskPriority(priority.lower()))
            except ValueError:
                pass

        if due_date:
            query = query.filter(Task.due_date == parse_due_date(due_date))

        if upcoming_days is not None:
            today = date.today()
            end_date = today + timedelta(days=upcoming_days)
            query = query.filter(and_(Task.due_date >= today, Task.due_date <= end_date))

        if order_by_created_desc:
            query = query.order_by(Task.created_at.desc())
        else:
            query = query.order_by(
                Task.due_date.asc().nullslast(),
                Task.due_time.asc().nullslast(),
            )

        return [t.to_dict() for t in query.all()]


def update_task_record(
    task_id: str,
    title: Optional[str] = None,
    description: Optional[str] = None,
    due_date: Optional[str] = None,
    due_time: Optional[str] = None,
    duration_minutes: Optional[int] = None,
    priority: Optional[str] = None,
    status: Optional[str] = None,
) -> tuple[Optional[dict], Optional[str], str]:
    """
    Update a task atomically. Checks scheduling conflicts BEFORE mutating fields.
    Returns (task_dict, conflict_msg, code) where code is 'ok'|'invalid_id'|'not_found'|'conflict'.
    """
    parsed_id = parse_uuid(task_id)
    if parsed_id is None:
        return None, None, "invalid_id"

    parsed_date = parse_due_date(due_date) if due_date is not None else None
    parsed_time = parse_due_time(due_time) if due_time is not None else None

    with get_db_session() as session:
        task = session.query(Task).filter(Task.id == parsed_id).first()
        if not task:
            return None, None, "not_found"

        candidate_date = parsed_date if due_date is not None else task.due_date
        candidate_time = parsed_time if due_time is not None else task.due_time
        candidate_duration = (
            max(1, int(duration_minutes))
            if duration_minutes is not None
            else (int(task.duration_minutes) if task.duration_minutes else 60)
        )

        if candidate_date and candidate_time:
            conflict = check_time_conflict(
                session,
                candidate_date,
                candidate_time,
                candidate_duration,
                exclude_id=parsed_id,
            )
            if conflict:
                return None, conflict, "conflict"

        if title is not None:
            task.title = title
        if description is not None:
            task.description = description
        if due_date is not None:
            task.due_date = parsed_date
        if due_time is not None:
            task.due_time = parsed_time
        if duration_minutes is not None:
            task.duration_minutes = candidate_duration
        if priority is not None:
            try:
                task.priority = TaskPriority(priority.lower())
            except ValueError:
                pass
        if status is not None:
            try:
                task.status = TaskStatus(status.lower())
            except ValueError:
                pass

        task.updated_at = utcnow()
        session.flush()
        return task.to_dict(), None, "ok"


def complete_task_record(task_id: str) -> tuple[Optional[dict], str]:
    """Mark a task completed. Returns (task_dict, code) where code is 'ok'|'invalid_id'|'not_found'."""
    parsed_id = parse_uuid(task_id)
    if parsed_id is None:
        return None, "invalid_id"

    with get_db_session() as session:
        task = session.query(Task).filter(Task.id == parsed_id).first()
        if not task:
            return None, "not_found"

        task.status = TaskStatus.completed
        task.updated_at = utcnow()
        session.flush()
        return task.to_dict(), "ok"


def delete_task_record(task_id: str) -> tuple[Optional[str], str]:
    """Delete a task. Returns (deleted_title, code) where code is 'ok'|'invalid_id'|'not_found'."""
    parsed_id = parse_uuid(task_id)
    if parsed_id is None:
        return None, "invalid_id"

    with get_db_session() as session:
        task = session.query(Task).filter(Task.id == parsed_id).first()
        if not task:
            return None, "not_found"

        title = task.title
        session.delete(task)
        return title, "ok"
