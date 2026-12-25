"""
Amica — Database Layer & Shared Task Operations
Centralized configuration, SQLAlchemy models, session management,
and shared task helpers used by both REST endpoints and AI tools.
"""

from __future__ import annotations

import calendar
import enum
import hashlib
import json
import logging
import os
import re
import uuid
from contextlib import contextmanager
from datetime import date, datetime, time, timedelta, timezone
from typing import Any, Optional
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from dotenv import load_dotenv
from personalities import get_personality_preset, normalize_vibe
from sqlalchemy import (
    Boolean,
    CheckConstraint,
    Column,
    Date,
    DateTime,
    Enum as SAEnum,
    Float,
    ForeignKey,
    Index,
    Integer,
    String,
    Text,
    Time,
    UniqueConstraint,
    Uuid,
    and_,
    create_engine,
    event,
    inspect,
    or_,
    text,
)
from sqlalchemy.engine import Engine
from sqlalchemy.exc import IntegrityError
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
LLM_ROULETTE_CONFIG_PATH = os.getenv("LLM_ROULETTE_CONFIG_PATH", "")
LLM_STRATEGY = os.getenv("LLM_STRATEGY", "priority")
DEFAULT_TIMEZONE = os.getenv("DEFAULT_TIMEZONE", "Asia/Kolkata")
PROACTIVE_OVERLOAD_THRESHOLD_MINUTES = int(
    os.getenv("PROACTIVE_OVERLOAD_THRESHOLD_MINUTES", "480")
)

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


@event.listens_for(Engine, "connect")
def _set_sqlite_pragma(dbapi_connection, _connection_record) -> None:
    """Enable foreign-key cascades and SET NULL on SQLite connections."""
    module_name = type(dbapi_connection).__module__
    if module_name.startswith("sqlite3"):
        cursor = dbapi_connection.cursor()
        cursor.execute("PRAGMA foreign_keys=ON")
        cursor.close()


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


ALLOWED_RECURRENCES = frozenset({"none", "daily", "weekly", "monthly"})

ALLOWED_MEMORY_CATEGORIES = frozenset(
    {
        "preference",
        "lifestyle",
        "wardrobe",
        "health",
        "nutrition",
        "routine",
        "goal",
        "fact",
    }
)

ALLOWED_MEMORY_SOURCES = frozenset({"explicit", "auto_extracted"})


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
    recurrence = Column(String(50), nullable=False, default="none", server_default="none")
    spawned_from_task_id = Column(
        Uuid(as_uuid=True),
        ForeignKey("tasks.id", ondelete="SET NULL"),
        nullable=True,
        unique=True,
    )
    tags_json = Column(Text, nullable=False, default="[]", server_default="[]")
    source_type = Column(String(30), nullable=True)
    source_provider = Column(String(40), nullable=True)
    source_account_id = Column(String(120), nullable=True)
    source_thread_id = Column(String(255), nullable=True)
    source_message_id = Column(String(255), nullable=True)
    source_status = Column(String(30), nullable=True)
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
            "recurrence": self.recurrence or "none",
            "spawned_from_task_id": (
                str(self.spawned_from_task_id) if self.spawned_from_task_id else None
            ),
            "tags": _safe_json_loads(self.tags_json, []) if self.tags_json else [],
            "source_type": self.source_type,
            "source_provider": self.source_provider,
            "source_account_id": self.source_account_id,
            "source_thread_id": self.source_thread_id,
            "source_message_id": self.source_message_id,
            "source_status": self.source_status,
            "created_at": self.created_at.isoformat() if self.created_at else None,
            "updated_at": self.updated_at.isoformat() if self.updated_at else None,
        }

    def __repr__(self) -> str:
        return f"<Task(id={self.id}, title='{self.title}', status='{self.status}')>"


class TaskDependency(Base):
    """Directed dependency edge: `task_id` depends on `depends_on_task_id`."""

    __tablename__ = "task_dependencies"
    __table_args__ = (
        CheckConstraint("task_id != depends_on_task_id", name="ck_no_self_dependency"),
    )

    task_id = Column(
        Uuid(as_uuid=True),
        ForeignKey("tasks.id", ondelete="CASCADE"),
        primary_key=True,
    )
    depends_on_task_id = Column(
        Uuid(as_uuid=True),
        ForeignKey("tasks.id", ondelete="CASCADE"),
        primary_key=True,
    )

    def __repr__(self) -> str:
        return f"<TaskDependency(task_id={self.task_id}, depends_on={self.depends_on_task_id})>"


class UserMemory(Base):
    """Long-term personal user memory scoped by user_id and unique key."""

    __tablename__ = "user_memories"
    __table_args__ = (
        UniqueConstraint("user_id", "key", name="uq_user_memory_user_key"),
    )

    id = Column(Uuid(as_uuid=True), primary_key=True, default=uuid.uuid4)
    user_id = Column(String(120), nullable=False, default="default_user", index=True)
    category = Column(String(50), nullable=False)
    key = Column(String(120), nullable=False)
    content = Column(Text, nullable=False)
    source = Column(String(30), nullable=False, default="explicit")
    created_at = Column(DateTime, default=utcnow)
    updated_at = Column(DateTime, default=utcnow, onupdate=utcnow)

    def to_dict(self) -> dict:
        """Convert memory record to a dictionary for serialization."""
        return {
            "id": str(self.id),
            "user_id": self.user_id,
            "category": self.category,
            "key": self.key,
            "content": self.content,
            "source": self.source,
            "created_at": self.created_at.isoformat() if self.created_at else None,
            "updated_at": self.updated_at.isoformat() if self.updated_at else None,
        }

    def __repr__(self) -> str:
        return (
            f"<UserMemory(id={self.id}, user_id='{self.user_id}', "
            f"category='{self.category}', key='{self.key}')>"
        )


class LLMRouterPreference(Base):
    """Persisted LLM router pool ordering and routing strategy preferences."""

    __tablename__ = "llm_router_preferences"

    key = Column(String(120), primary_key=True)
    value_json = Column(Text, nullable=False)
    updated_at = Column(DateTime, default=utcnow, onupdate=utcnow)


class User(Base):
    """User anchor table for cascading user-scoped wellness ownership."""

    __tablename__ = "users"

    id = Column(String(120), primary_key=True)
    created_at = Column(DateTime, default=utcnow)
    updated_at = Column(DateTime, default=utcnow, onupdate=utcnow)


class UserHealthProfile(Base):
    """One-per-user physical health profile, preferences, allergies, and targets."""

    __tablename__ = "user_health_profiles"

    id = Column(Uuid(as_uuid=True), primary_key=True, default=uuid.uuid4)
    user_id = Column(
        String(120),
        ForeignKey("users.id", ondelete="CASCADE"),
        nullable=False,
        unique=True,
        index=True,
    )
    age = Column(Integer, nullable=True)
    sex = Column(String(20), nullable=True)
    height_cm = Column(Float, nullable=True)
    activity_level = Column(String(30), nullable=True)
    goal = Column(String(30), nullable=True)
    dietary_preferences = Column(Text, nullable=False, default="[]")
    allergies = Column(Text, nullable=False, default="[]")
    water_target_ml = Column(Integer, nullable=True)
    sleep_target_hrs = Column(Float, nullable=True)
    weekly_workout_days = Column(Integer, nullable=True)
    created_at = Column(DateTime, default=utcnow)
    updated_at = Column(DateTime, default=utcnow, onupdate=utcnow)

    def to_dict(self) -> dict[str, Any]:
        return {
            "id": str(self.id),
            "user_id": self.user_id,
            "age": self.age,
            "sex": self.sex,
            "height_cm": self.height_cm,
            "activity_level": self.activity_level,
            "goal": self.goal,
            "dietary_preferences": _safe_json_loads(self.dietary_preferences, []),
            "allergies": _safe_json_loads(self.allergies, []),
            "water_target_ml": self.water_target_ml,
            "sleep_target_hrs": self.sleep_target_hrs,
            "weekly_workout_days": self.weekly_workout_days,
            "created_at": self.created_at.isoformat() if self.created_at else None,
            "updated_at": self.updated_at.isoformat() if self.updated_at else None,
        }


class UserPreference(Base):
    """One-per-user personalization preferences (active personality vibe and future extensions)."""

    __tablename__ = "user_preferences"

    id = Column(Uuid(as_uuid=True), primary_key=True, default=uuid.uuid4)
    user_id = Column(
        String(120),
        ForeignKey("users.id", ondelete="CASCADE"),
        nullable=False,
        unique=True,
        index=True,
    )
    vibe = Column(String(40), nullable=False, default="warm")
    extensions_json = Column(Text, nullable=False, default="{}")
    created_at = Column(DateTime, default=utcnow)
    updated_at = Column(DateTime, default=utcnow, onupdate=utcnow)

    def to_dict(self) -> dict[str, Any]:
        safe_vibe = get_personality_preset(self.vibe or "").id
        return {
            "id": str(self.id),
            "user_id": self.user_id,
            "vibe": safe_vibe,
            "created_at": self.created_at.isoformat() if self.created_at else None,
            "updated_at": self.updated_at.isoformat() if self.updated_at else None,
        }


class UserCondition(Base):
    """User-scoped physical health condition with deterministic rules and MedlinePlus refs."""

    __tablename__ = "user_conditions"
    __table_args__ = (
        Index("ix_user_conditions_user_status", "user_id", "status"),
        Index("ix_user_conditions_user_updated", "user_id", "updated_at"),
    )

    id = Column(Uuid(as_uuid=True), primary_key=True, default=uuid.uuid4)
    user_id = Column(
        String(120),
        ForeignKey("users.id", ondelete="CASCADE"),
        nullable=False,
        index=True,
    )
    canonical_name = Column(String(150), nullable=False)
    condition_key = Column(String(100), nullable=True)
    icd10_code = Column(String(30), nullable=True)
    status = Column(String(20), nullable=False, default="active")
    severity = Column(String(30), nullable=True)
    notes = Column(Text, nullable=True)
    constraint_tags = Column(Text, nullable=False, default="{}")
    medlineplus_summary = Column(Text, nullable=True)
    medlineplus_url = Column(String(500), nullable=True)
    cached_at = Column(DateTime, nullable=True)
    created_at = Column(DateTime, default=utcnow)
    updated_at = Column(DateTime, default=utcnow, onupdate=utcnow)

    def to_dict(self) -> dict[str, Any]:
        return {
            "id": str(self.id),
            "user_id": self.user_id,
            "canonical_name": self.canonical_name,
            "condition_key": self.condition_key,
            "icd10_code": self.icd10_code,
            "status": self.status,
            "severity": self.severity,
            "notes": self.notes,
            "constraint_tags": _safe_json_loads(self.constraint_tags, {}),
            "medlineplus_summary": self.medlineplus_summary,
            "medlineplus_url": self.medlineplus_url,
            "cached_at": self.cached_at.isoformat() if self.cached_at else None,
            "created_at": self.created_at.isoformat() if self.created_at else None,
            "updated_at": self.updated_at.isoformat() if self.updated_at else None,
        }


class HealthMetric(Base):
    """User-scoped canonical health metrics (weight, sleep, hydration, steps, check-ins)."""

    __tablename__ = "health_metrics"
    __table_args__ = (
        Index("ix_health_metrics_user_logged_at", "user_id", "logged_at"),
        Index("ix_health_metrics_user_type_logged", "user_id", "metric_type", "logged_at"),
    )

    id = Column(Uuid(as_uuid=True), primary_key=True, default=uuid.uuid4)
    user_id = Column(
        String(120),
        ForeignKey("users.id", ondelete="CASCADE"),
        nullable=False,
        index=True,
    )
    metric_type = Column(String(50), nullable=False)
    value = Column(Float, nullable=False)
    unit = Column(String(20), nullable=False)
    measurement_type = Column(String(20), nullable=False, default="point")
    sleep_start = Column(DateTime, nullable=True)
    sleep_end = Column(DateTime, nullable=True)
    wake_date = Column(Date, nullable=True)
    notes = Column(Text, nullable=True)
    source = Column(String(30), nullable=False, default="chat")
    logged_at = Column(DateTime, nullable=False, default=utcnow)

    def to_dict(self) -> dict[str, Any]:
        return {
            "id": str(self.id),
            "user_id": self.user_id,
            "metric_type": self.metric_type,
            "value": self.value,
            "unit": self.unit,
            "measurement_type": self.measurement_type,
            "sleep_start": self.sleep_start.isoformat() if self.sleep_start else None,
            "sleep_end": self.sleep_end.isoformat() if self.sleep_end else None,
            "wake_date": self.wake_date.isoformat() if self.wake_date else None,
            "notes": self.notes,
            "source": self.source,
            "logged_at": self.logged_at.isoformat() if self.logged_at else None,
        }


class WorkoutSession(Base):
    """User-scoped workout session log."""

    __tablename__ = "workout_sessions"
    __table_args__ = (
        Index("ix_workout_sessions_user_logged_at", "user_id", "logged_at"),
    )

    id = Column(Uuid(as_uuid=True), primary_key=True, default=uuid.uuid4)
    user_id = Column(
        String(120),
        ForeignKey("users.id", ondelete="CASCADE"),
        nullable=False,
        index=True,
    )
    activity_type = Column(String(60), nullable=False)
    duration_minutes = Column(Integer, nullable=False)
    calories_burned = Column(Integer, nullable=True)
    estimated_with_default_weight = Column(Boolean, nullable=False, default=False)
    avg_heart_rate = Column(Integer, nullable=True)
    max_heart_rate = Column(Integer, nullable=True)
    distance_km = Column(Float, nullable=True)
    notes = Column(Text, nullable=True)
    source = Column(String(30), nullable=False, default="chat")
    logged_at = Column(DateTime, nullable=False, default=utcnow)
    ended_at = Column(DateTime, nullable=True)

    def to_dict(self) -> dict[str, Any]:
        return {
            "id": str(self.id),
            "user_id": self.user_id,
            "activity_type": self.activity_type,
            "duration_minutes": self.duration_minutes,
            "calories_burned": self.calories_burned,
            "estimated_with_default_weight": bool(self.estimated_with_default_weight),
            "avg_heart_rate": self.avg_heart_rate,
            "max_heart_rate": self.max_heart_rate,
            "distance_km": self.distance_km,
            "notes": self.notes,
            "source": self.source,
            "logged_at": self.logged_at.isoformat() if self.logged_at else None,
            "ended_at": self.ended_at.isoformat() if self.ended_at else None,
        }


class DietPlan(Base):
    """User-scoped daily meal template and macro targets (single active plan per user)."""

    __tablename__ = "diet_plans"
    __table_args__ = (
        Index("ix_diet_plans_user_active_created", "user_id", "is_active", "created_at"),
    )

    id = Column(Uuid(as_uuid=True), primary_key=True, default=uuid.uuid4)
    user_id = Column(
        String(120),
        ForeignKey("users.id", ondelete="CASCADE"),
        nullable=False,
        index=True,
    )
    name = Column(String(120), nullable=False)
    goal = Column(String(30), nullable=True)
    target_calories = Column(Integer, nullable=True)
    target_protein_g = Column(Integer, nullable=True)
    target_carbs_g = Column(Integer, nullable=True)
    target_fat_g = Column(Integer, nullable=True)
    meals_json = Column(Text, nullable=False)
    is_active = Column(Boolean, nullable=False, default=True)
    active_from = Column(Date, nullable=False)
    active_until = Column(Date, nullable=True)
    created_at = Column(DateTime, default=utcnow)
    updated_at = Column(DateTime, default=utcnow, onupdate=utcnow)

    def to_dict(self) -> dict[str, Any]:
        return {
            "id": str(self.id),
            "user_id": self.user_id,
            "name": self.name,
            "goal": self.goal,
            "target_calories": self.target_calories,
            "target_protein_g": self.target_protein_g,
            "target_carbs_g": self.target_carbs_g,
            "target_fat_g": self.target_fat_g,
            "meals": _safe_json_loads(self.meals_json, []),
            "is_active": bool(self.is_active),
            "active_from": self.active_from.isoformat() if self.active_from else None,
            "active_until": self.active_until.isoformat() if self.active_until else None,
            "created_at": self.created_at.isoformat() if self.created_at else None,
            "updated_at": self.updated_at.isoformat() if self.updated_at else None,
        }


class MealLog(Base):
    """User-scoped consumed meal log."""

    __tablename__ = "meal_logs"
    __table_args__ = (
        Index("ix_meal_logs_user_logged_at", "user_id", "logged_at"),
        Index(
            "ix_meal_logs_user_calc_id",
            "user_id",
            "calculation_id",
            unique=True,
            sqlite_where=text("calculation_id IS NOT NULL"),
            postgresql_where=text("calculation_id IS NOT NULL"),
        ),
    )

    id = Column(Uuid(as_uuid=True), primary_key=True, default=uuid.uuid4)
    user_id = Column(
        String(120),
        ForeignKey("users.id", ondelete="CASCADE"),
        nullable=False,
        index=True,
    )
    meal_name = Column(String(150), nullable=False)
    meal_type = Column(String(30), nullable=False, default="snack")
    ingredients_json = Column(Text, nullable=True)
    calories = Column(Integer, nullable=False, default=0)
    protein_g = Column(Float, nullable=False, default=0.0)
    carbs_g = Column(Float, nullable=False, default=0.0)
    fat_g = Column(Float, nullable=False, default=0.0)
    fiber_g = Column(Float, nullable=False, default=0.0)
    allergen_warning = Column(Text, nullable=True)
    calculation_id = Column(String(80), nullable=True)
    source = Column(String(30), nullable=False, default="chat")
    logged_at = Column(DateTime, nullable=False, default=utcnow)

    def to_dict(self) -> dict[str, Any]:
        return {
            "id": str(self.id),
            "user_id": self.user_id,
            "meal_name": self.meal_name,
            "meal_type": self.meal_type,
            "ingredients": _safe_json_loads(self.ingredients_json, []),
            "calories": self.calories,
            "protein_g": self.protein_g,
            "carbs_g": self.carbs_g,
            "fat_g": self.fat_g,
            "fiber_g": self.fiber_g,
            "allergen_warning": _safe_json_loads(self.allergen_warning, None),
            "calculation_id": self.calculation_id,
            "source": self.source,
            "logged_at": self.logged_at.isoformat() if self.logged_at else None,
        }


class MealCalculationDraft(Base):
    """User-scoped, expiring, idempotent meal calculation draft."""

    __tablename__ = "meal_calculation_drafts"
    __table_args__ = (
        Index("ix_meal_calc_drafts_user_expires", "user_id", "expires_at"),
    )

    id = Column(String(64), primary_key=True)
    user_id = Column(
        String(120),
        ForeignKey("users.id", ondelete="CASCADE"),
        nullable=False,
        index=True,
    )
    payload_json = Column(Text, nullable=False)
    logged_meal_id = Column(Uuid(as_uuid=True), nullable=True)
    expires_at = Column(DateTime, nullable=False)
    created_at = Column(DateTime, default=utcnow)


# ---------------------------------------------------------------------------
# Database Initialization & Session Context
# ---------------------------------------------------------------------------
def init_db() -> None:
    """Create all tables if they don't exist and apply safe column upgrades."""
    try:
        import email_service.models  # noqa: F401
    except Exception:
        pass
    Base.metadata.create_all(bind=engine)
    _migrate_duration_column_if_needed()
    _migrate_task_phase_c_columns()
    _migrate_task_email_source_columns()
    _migrate_email_pending_action_columns()
    _migrate_meal_log_calc_id_index()
    _seed_existing_users()
    print("[OK] Database tables created/verified.")


def _migrate_email_pending_action_columns() -> None:
    """Idempotently upgrade email_pending_actions for in-chat approval & atomic send lifecycle."""
    inspector = inspect(engine)
    if not inspector.has_table("email_pending_actions"):
        return

    if engine.dialect.name == "postgresql":
        with engine.begin() as conn:
            stmts = (
                "ALTER TABLE email_pending_actions ADD COLUMN IF NOT EXISTS chat_thread_id VARCHAR(120)",
                "ALTER TABLE email_pending_actions ADD COLUMN IF NOT EXISTS client_message_id VARCHAR(255)",
                "ALTER TABLE email_pending_actions ADD COLUMN IF NOT EXISTS claimed_at TIMESTAMP",
                "ALTER TABLE email_pending_actions ADD COLUMN IF NOT EXISTS last_error VARCHAR(300)",
                "ALTER TABLE email_pending_actions ALTER COLUMN status TYPE VARCHAR(30)",
                (
                    "CREATE INDEX IF NOT EXISTS ix_email_pending_action_user_chat_status "
                    "ON email_pending_actions (user_id, chat_thread_id, status)"
                ),
            )
            for stmt in stmts:
                conn.execute(text(stmt))
        return

    if engine.dialect.name == "sqlite":
        existing_cols = {
            col["name"] for col in inspector.get_columns("email_pending_actions")
        }
        additions = (
            ("chat_thread_id", "VARCHAR(120)"),
            ("client_message_id", "VARCHAR(255)"),
            ("claimed_at", "DATETIME"),
            ("last_error", "VARCHAR(300)"),
        )
        with engine.begin() as conn:
            for col_name, col_def in additions:
                if col_name not in existing_cols:
                    conn.execute(
                        text(f"ALTER TABLE email_pending_actions ADD COLUMN {col_name} {col_def}")
                    )
            conn.execute(
                text(
                    "CREATE INDEX IF NOT EXISTS ix_email_pending_action_user_chat_status "
                    "ON email_pending_actions (user_id, chat_thread_id, status)"
                )
            )


def _migrate_task_email_source_columns() -> None:
    """Idempotently add email source-linking and tags columns to tasks."""
    if engine.dialect.name == "postgresql":
        with engine.begin() as conn:
            stmts = (
                "ALTER TABLE tasks ADD COLUMN IF NOT EXISTS tags_json TEXT NOT NULL DEFAULT '[]'",
                "ALTER TABLE tasks ADD COLUMN IF NOT EXISTS source_type VARCHAR(30)",
                "ALTER TABLE tasks ADD COLUMN IF NOT EXISTS source_provider VARCHAR(40)",
                "ALTER TABLE tasks ADD COLUMN IF NOT EXISTS source_account_id VARCHAR(120)",
                "ALTER TABLE tasks ADD COLUMN IF NOT EXISTS source_thread_id VARCHAR(255)",
                "ALTER TABLE tasks ADD COLUMN IF NOT EXISTS source_message_id VARCHAR(255)",
                "ALTER TABLE tasks ADD COLUMN IF NOT EXISTS source_status VARCHAR(30)",
            )
            for stmt in stmts:
                conn.execute(text(stmt))
        return

    if engine.dialect.name == "sqlite":
        existing_cols = {col["name"] for col in inspect(engine).get_columns("tasks")}
        additions = (
            ("tags_json", "TEXT NOT NULL DEFAULT '[]'"),
            ("source_type", "VARCHAR(30)"),
            ("source_provider", "VARCHAR(40)"),
            ("source_account_id", "VARCHAR(120)"),
            ("source_thread_id", "VARCHAR(255)"),
            ("source_message_id", "VARCHAR(255)"),
            ("source_status", "VARCHAR(30)"),
        )
        with engine.begin() as conn:
            for col_name, col_def in additions:
                if col_name not in existing_cols:
                    conn.execute(text(f"ALTER TABLE tasks ADD COLUMN {col_name} {col_def}"))


def _migrate_meal_log_calc_id_index() -> None:
    """Idempotently ensure unique partial index on meal_logs (user_id, calculation_id)."""
    try:
        with engine.begin() as conn:
            conn.execute(
                text(
                    "CREATE UNIQUE INDEX IF NOT EXISTS ix_meal_logs_user_calc_id "
                    "ON meal_logs (user_id, calculation_id) "
                    "WHERE calculation_id IS NOT NULL"
                )
            )
    except Exception:
        # Ignore if dialect or legacy rows disallow index creation during startup
        pass


def _seed_existing_users() -> None:
    """Idempotently populate users anchor rows for default_user and existing memory owners."""
    try:
        with get_db_session() as session:
            user_ids = {"default_user"}
            rows = session.query(UserMemory.user_id).distinct().all()
            for (uid,) in rows:
                clean_uid = (uid or "").strip()
                if clean_uid:
                    user_ids.add(clean_uid)
            existing = {
                uid for (uid,) in session.query(User.id).filter(User.id.in_(user_ids)).all()
            }
            for uid in sorted(user_ids):
                if uid not in existing:
                    session.add(User(id=uid))
    except Exception:
        pass


def _migrate_task_phase_c_columns() -> None:
    """Idempotently add Phase C recurrence and lineage columns to tasks."""
    if engine.dialect.name == "postgresql":
        with engine.begin() as conn:
            conn.execute(
                text(
                    "ALTER TABLE tasks ADD COLUMN IF NOT EXISTS recurrence "
                    "VARCHAR(50) NOT NULL DEFAULT 'none'"
                )
            )
            conn.execute(
                text(
                    "ALTER TABLE tasks ADD COLUMN IF NOT EXISTS spawned_from_task_id "
                    "UUID UNIQUE REFERENCES tasks(id) ON DELETE SET NULL"
                )
            )
        return

    if engine.dialect.name == "sqlite":
        existing_cols = {col["name"] for col in inspect(engine).get_columns("tasks")}
        with engine.begin() as conn:
            if "recurrence" not in existing_cols:
                conn.execute(
                    text(
                        "ALTER TABLE tasks ADD COLUMN recurrence "
                        "VARCHAR(50) NOT NULL DEFAULT 'none'"
                    )
                )
            if "spawned_from_task_id" not in existing_cols:
                conn.execute(
                    text(
                        "ALTER TABLE tasks ADD COLUMN spawned_from_task_id "
                        "CHAR(32) REFERENCES tasks(id) ON DELETE SET NULL"
                    )
                )
            conn.execute(
                text(
                    "CREATE UNIQUE INDEX IF NOT EXISTS ix_tasks_spawned_from_task_id "
                    "ON tasks (spawned_from_task_id)"
                )
            )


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


def validate_recurrence(value: Optional[str]) -> str:
    """Validate and normalize task recurrence ('none', 'daily', 'weekly', 'monthly')."""
    if value is None or not str(value).strip():
        return "none"
    normalized = str(value).strip().lower()
    if normalized not in ALLOWED_RECURRENCES:
        allowed = ", ".join(sorted(ALLOWED_RECURRENCES))
        raise ValueError(f"Invalid recurrence '{value}'. Allowed: {allowed}")
    return normalized


def resolve_timezone(
    tz_name: Optional[str] = None,
    user_id: str = "default_user",
) -> tuple[ZoneInfo, str]:
    """Resolve a ZoneInfo from explicit tz_name, user_memories, or Asia/Kolkata fallback."""
    if tz_name and tz_name.strip():
        candidate = tz_name.strip()
        try:
            return ZoneInfo(candidate), candidate
        except (ZoneInfoNotFoundError, KeyError):
            pass

    scoped_user_id = (user_id or "default_user").strip() or "default_user"
    try:
        with get_db_session() as session:
            mem = (
                session.query(UserMemory)
                .filter(
                    and_(
                        UserMemory.user_id == scoped_user_id,
                        UserMemory.key.in_(["timezone", "user_timezone", "time_zone"]),
                    )
                )
                .order_by(UserMemory.updated_at.desc())
                .first()
            )
            if mem and mem.content:
                candidate = mem.content.strip()
                try:
                    return ZoneInfo(candidate), candidate
                except (ZoneInfoNotFoundError, KeyError):
                    pass
    except Exception:
        pass

    fallback = DEFAULT_TIMEZONE or "Asia/Kolkata"
    try:
        return ZoneInfo(fallback), fallback
    except (ZoneInfoNotFoundError, KeyError):
        return ZoneInfo("Asia/Kolkata"), "Asia/Kolkata"


def add_months(d: date, months: int = 1) -> date:
    """Advance a calendar date by N months with month-end clamping (Jan 31 -> Feb 28/29)."""
    total_months = (d.year * 12 + (d.month - 1)) + months
    year = total_months // 12
    month = (total_months % 12) + 1
    last_day = calendar.monthrange(year, month)[1]
    return date(year, month, min(d.day, last_day))


def _advance_recurrence_date(d: date, recurrence: str) -> date:
    """Advance a date by one recurrence interval."""
    if recurrence == "daily":
        return d + timedelta(days=1)
    if recurrence == "weekly":
        return d + timedelta(weeks=1)
    if recurrence == "monthly":
        return add_months(d, 1)
    raise ValueError(f"Cannot advance non-recurring interval '{recurrence}'")


def compute_next_due_schedule(
    due_date_local: Optional[date],
    due_time_local: Optional[time],
    recurrence: str,
    tz_name: Optional[str] = None,
    user_id: str = "default_user",
    now_utc: Optional[datetime] = None,
) -> tuple[date, Optional[time]]:
    """
    Compute the next occurrence anchored to the original local schedule.
    Advances by +1 day / +1 week / +1 month until strictly in the future vs now_local.
    """
    norm_rec = validate_recurrence(recurrence)
    if norm_rec == "none":
        raise ValueError("Cannot compute next occurrence for recurrence='none'")

    tz, _ = resolve_timezone(tz_name=tz_name, user_id=user_id)
    now_aware = now_utc or datetime.now(timezone.utc)
    if now_aware.tzinfo is None:
        now_aware = now_aware.replace(tzinfo=timezone.utc)
    now_local = now_aware.astimezone(tz)

    next_date = due_date_local if due_date_local is not None else now_local.date()

    while True:
        next_date = _advance_recurrence_date(next_date, norm_rec)
        if due_time_local is not None:
            candidate_local = datetime.combine(next_date, due_time_local, tzinfo=tz)
            if candidate_local > now_local:
                break
        else:
            if next_date > now_local.date():
                break

    return next_date, due_time_local


# ---------------------------------------------------------------------------
# Dependency Graph Helpers
# ---------------------------------------------------------------------------
def _parse_and_validate_dependency_ids(
    session: Session,
    depends_on_ids: list[str],
    task_id: Optional[uuid.UUID] = None,
) -> list[uuid.UUID]:
    """Parse, deduplicate, and verify existence of parent dependency task IDs."""
    parsed_ids: list[uuid.UUID] = []
    seen: set[uuid.UUID] = set()
    for raw_id in depends_on_ids:
        uid = parse_uuid(raw_id)
        if uid is None:
            raise ValueError(f"Invalid dependency task ID: '{raw_id}'.")
        if task_id is not None and uid == task_id:
            raise ValueError(
                f"Circular dependency detected: task '{task_id}' cannot depend on itself."
            )
        if uid not in seen:
            seen.add(uid)
            parsed_ids.append(uid)

    if parsed_ids:
        existing_rows = session.query(Task.id).filter(Task.id.in_(parsed_ids)).all()
        existing_ids = {row[0] for row in existing_rows}
        missing = [str(uid) for uid in parsed_ids if uid not in existing_ids]
        if missing:
            raise ValueError(f"Dependency task(s) not found: {', '.join(missing)}")

    return parsed_ids


def _detect_dependency_cycle(
    session: Session,
    target_task_id: uuid.UUID,
    proposed_dep_ids: list[uuid.UUID],
) -> Optional[list[uuid.UUID]]:
    """
    Run deterministic 3-color DFS on the task dependency graph with `target_task_id`'s
    proposed parents applied. Returns the cycle path if a cycle exists, else None.
    """
    adj: dict[uuid.UUID, list[uuid.UUID]] = {}
    for edge_task_id, edge_dep_id in session.query(
        TaskDependency.task_id, TaskDependency.depends_on_task_id
    ).all():
        adj.setdefault(edge_task_id, []).append(edge_dep_id)

    adj[target_task_id] = list(proposed_dep_ids)

    all_nodes = set(adj.keys())
    for deps in adj.values():
        all_nodes.update(deps)

    for node in adj:
        adj[node] = sorted(adj[node], key=str)

    WHITE, GRAY, BLACK = 0, 1, 2
    color: dict[uuid.UUID, int] = {node: WHITE for node in all_nodes}
    path: list[uuid.UUID] = []

    def dfs(node: uuid.UUID) -> Optional[list[uuid.UUID]]:
        color[node] = GRAY
        path.append(node)
        for neighbor in adj.get(node, []):
            state = color.get(neighbor, WHITE)
            if state == GRAY:
                idx = path.index(neighbor)
                return path[idx:] + [neighbor]
            if state == WHITE:
                cycle = dfs(neighbor)
                if cycle is not None:
                    return cycle
        path.pop()
        color[node] = BLACK
        return None

    ordered_nodes = [target_task_id] + sorted(
        (n for n in all_nodes if n != target_task_id),
        key=str,
    )
    for node in ordered_nodes:
        if color.get(node, WHITE) == WHITE:
            cycle = dfs(node)
            if cycle is not None:
                return cycle
    return None


def _replace_task_dependencies(
    session: Session,
    task_id: uuid.UUID,
    dep_uuids: list[uuid.UUID],
) -> None:
    """Replace all dependency edges for `task_id` inside the active session."""
    session.query(TaskDependency).filter(TaskDependency.task_id == task_id).delete(
        synchronize_session=False
    )
    for dep_id in dep_uuids:
        session.add(TaskDependency(task_id=task_id, depends_on_task_id=dep_id))


def _get_task_dependencies_map(
    session: Session,
    task_ids: list[uuid.UUID],
) -> dict[uuid.UUID, list[str]]:
    """Fetch mapping of task_id -> sorted list of parent task ID strings."""
    if not task_ids:
        return {}
    rows = (
        session.query(TaskDependency.task_id, TaskDependency.depends_on_task_id)
        .filter(TaskDependency.task_id.in_(task_ids))
        .all()
    )
    dep_map: dict[uuid.UUID, list[str]] = {tid: [] for tid in task_ids}
    for tid, dep_id in rows:
        dep_map.setdefault(tid, []).append(str(dep_id))
    for tid in dep_map:
        dep_map[tid].sort()
    return dep_map


def _serialize_task_with_deps(session: Session, task: Task) -> dict:
    """Serialize a Task including its `depends_on_ids` list."""
    data = task.to_dict()
    dep_map = _get_task_dependencies_map(session, [task.id])
    data["depends_on_ids"] = dep_map.get(task.id, [])
    return data


# ---------------------------------------------------------------------------
# Shared Task Helpers
# ---------------------------------------------------------------------------
def find_time_conflicts(
    session: Session,
    check_date: date,
    check_time: time,
    duration_minutes: int,
    exclude_id: Optional[uuid.UUID] = None,
) -> dict:
    """
    Check if a proposed time slot overlaps with any non-completed task on the same date.
    Returns a structured payload:
      {"has_conflict": bool, "conflicts": [...], "severity": "warning"|"none"}.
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
    for t in query.order_by(Task.due_time.asc()).all():
        task_start = datetime.combine(t.due_date, t.due_time)
        task_duration = int(t.duration_minutes) if t.duration_minutes else 60
        task_end = task_start + timedelta(minutes=task_duration)

        if proposed_start < task_end and task_start < proposed_end:
            conflicts.append(
                {
                    "task_id": str(t.id),
                    "title": t.title,
                    "due_date": t.due_date.isoformat(),
                    "start_time": t.due_time.strftime("%H:%M"),
                    "end_time": task_end.strftime("%H:%M"),
                    "duration_minutes": task_duration,
                }
            )

    if conflicts:
        return {
            "has_conflict": True,
            "conflicts": conflicts,
            "severity": "warning",
        }
    return {
        "has_conflict": False,
        "conflicts": [],
        "severity": "none",
    }


def check_time_conflict(
    session: Session,
    check_date: date,
    check_time: time,
    duration_minutes: int,
    exclude_id: Optional[uuid.UUID] = None,
) -> Optional[str]:
    """
    Check if a proposed time slot overlaps with any non-completed task on the same date.
    Returns a human-readable conflict summary string, or None when clear.
    """
    info = find_time_conflicts(
        session,
        check_date,
        check_time,
        duration_minutes,
        exclude_id=exclude_id,
    )
    if not info["has_conflict"]:
        return None

    proposed_end = datetime.combine(check_date, check_time) + timedelta(minutes=duration_minutes)
    lines = [
        f"  • '{c['title']}' ({c['start_time']}–{c['end_time']}, {c['duration_minutes']}min)"
        for c in info["conflicts"]
    ]
    return (
        f"Time slot {check_time.strftime('%H:%M')}"
        f"–{proposed_end.strftime('%H:%M')} "
        f"conflicts with:\n" + "\n".join(lines)
    )


def create_task_record(
    title: str,
    description: str = "",
    due_date: Optional[str] = None,
    due_time: Optional[str] = None,
    duration_minutes: int = 60,
    priority: str = "medium",
    recurrence: str = "none",
    depends_on_ids: Optional[list[str]] = None,
    tags: Optional[list[str]] = None,
    source_type: Optional[str] = None,
    source_provider: Optional[str] = None,
    source_account_id: Optional[str] = None,
    source_thread_id: Optional[str] = None,
    source_message_id: Optional[str] = None,
    source_status: Optional[str] = None,
) -> tuple[dict, dict]:
    """
    Create a task with optional recurrence, dependencies, and external source links.
    Scheduling overlaps are non-blocking and returned as structured warnings.
    Returns (task_dict, overlap_info).
    """
    parsed_date = parse_due_date(due_date)
    parsed_time = parse_due_time(due_time)
    if parsed_time is not None and parsed_date is None:
        raise ValueError("due_time requires due_date (YYYY-MM-DD).")
    task_priority = parse_priority(priority)
    norm_recurrence = validate_recurrence(recurrence)
    duration = max(1, int(duration_minutes))
    norm_tags: list[str] = []
    for raw_tag in tags or []:
        t = str(raw_tag or "").strip().lower()
        if t and t not in norm_tags:
            norm_tags.append(t)

    with get_db_session() as session:
        new_id = uuid.uuid4()
        dep_uuids: list[uuid.UUID] = []
        if depends_on_ids:
            dep_uuids = _parse_and_validate_dependency_ids(
                session, depends_on_ids, task_id=new_id
            )
            cycle = _detect_dependency_cycle(session, new_id, dep_uuids)
            if cycle is not None:
                chain = " -> ".join(str(uid) for uid in cycle)
                raise ValueError(f"Circular dependency detected: {chain}")

        overlap_info: dict = {"has_conflict": False, "conflicts": [], "severity": "none"}
        if parsed_date and parsed_time:
            overlap_info = find_time_conflicts(session, parsed_date, parsed_time, duration)

        new_task = Task(
            id=new_id,
            title=title,
            description=description,
            due_date=parsed_date,
            due_time=parsed_time,
            duration_minutes=duration,
            priority=task_priority,
            status=TaskStatus.pending,
            recurrence=norm_recurrence,
            tags_json=json.dumps(norm_tags),
            source_type=source_type,
            source_provider=source_provider,
            source_account_id=source_account_id,
            source_thread_id=source_thread_id,
            source_message_id=source_message_id,
            source_status=source_status,
        )
        session.add(new_task)
        session.flush()

        if dep_uuids:
            _replace_task_dependencies(session, new_task.id, dep_uuids)
            session.flush()

        return _serialize_task_with_deps(session, new_task), overlap_info


def _build_task_query(
    session: Session,
    *,
    status: Optional[str] = None,
    priority: Optional[str] = None,
    due_date: Optional[str] = None,
    upcoming_days: Optional[int] = None,
    exclude_completed: bool = False,
    scheduled_only: bool = False,
    order_by_created_desc: bool = False,
):
    """Build a filtered, ordered Task SQLAlchemy query."""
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
    return query


def _serialize_task_list(session: Session, tasks: list[Task]) -> list[dict]:
    """Serialize Task rows with their depends_on_ids in a single batch query."""
    dep_map = _get_task_dependencies_map(session, [t.id for t in tasks])
    results: list[dict] = []
    for t in tasks:
        d = t.to_dict()
        d["depends_on_ids"] = dep_map.get(t.id, [])
        results.append(d)
    return results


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
        query = _build_task_query(
            session,
            status=status,
            priority=priority,
            due_date=due_date,
            upcoming_days=upcoming_days,
            exclude_completed=exclude_completed,
            scheduled_only=scheduled_only,
            order_by_created_desc=order_by_created_desc,
        )
        return _serialize_task_list(session, query.all())


def query_task_records(
    status: Optional[str] = None,
    priority: Optional[str] = None,
    due_date: Optional[str] = None,
    upcoming_days: Optional[int] = None,
    exclude_completed: bool = False,
    scheduled_only: bool = False,
    order_by_created_desc: bool = False,
    limit: int = 50,
) -> tuple[list[dict], int, bool]:
    """Query tasks with bounded pagination, returning (tasks, total, truncated)."""
    clamped_limit = max(1, min(200, int(limit)))
    with get_db_session() as session:
        query = _build_task_query(
            session,
            status=status,
            priority=priority,
            due_date=due_date,
            upcoming_days=upcoming_days,
            exclude_completed=exclude_completed,
            scheduled_only=scheduled_only,
            order_by_created_desc=order_by_created_desc,
        )
        total = query.count()
        tasks = query.limit(clamped_limit).all()
        serialized = _serialize_task_list(session, tasks)
        return serialized, total, total > len(serialized)


def update_task_record(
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
    tags: Optional[list[str]] = None,
    source_status: Optional[str] = None,
    source_message_id: Optional[str] = None,
) -> tuple[Optional[dict], Optional[dict], str]:
    """
    Update a task atomically. Validates dependencies (with DFS cycle check)
    and recurrence BEFORE mutating fields. Overlap checks are non-blocking warnings.
    Returns (task_dict, overlap_info, code) where code is 'ok'|'invalid_id'|'not_found'.
    """
    parsed_id = parse_uuid(task_id)
    if parsed_id is None:
        return None, None, "invalid_id"

    parsed_date = parse_due_date(due_date) if due_date is not None else None
    parsed_time = parse_due_time(due_time) if due_time is not None else None
    norm_recurrence = validate_recurrence(recurrence) if recurrence is not None else None

    with get_db_session() as session:
        task = session.query(Task).filter(Task.id == parsed_id).first()
        if not task:
            return None, None, "not_found"

        dep_uuids: Optional[list[uuid.UUID]] = None
        if depends_on_ids is not None:
            dep_uuids = _parse_and_validate_dependency_ids(
                session, depends_on_ids, task_id=parsed_id
            )
            cycle = _detect_dependency_cycle(session, parsed_id, dep_uuids)
            if cycle is not None:
                chain = " -> ".join(str(uid) for uid in cycle)
                raise ValueError(f"Circular dependency detected: {chain}")

        candidate_date = parsed_date if due_date is not None else task.due_date
        candidate_time = parsed_time if due_time is not None else task.due_time
        if candidate_time is not None and candidate_date is None:
            raise ValueError("due_time requires a due_date on the task.")
        candidate_duration = (
            max(1, int(duration_minutes))
            if duration_minutes is not None
            else (int(task.duration_minutes) if task.duration_minutes else 60)
        )

        overlap_info: dict = {"has_conflict": False, "conflicts": [], "severity": "none"}
        if candidate_date and candidate_time:
            overlap_info = find_time_conflicts(
                session,
                candidate_date,
                candidate_time,
                candidate_duration,
                exclude_id=parsed_id,
            )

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
        if norm_recurrence is not None:
            task.recurrence = norm_recurrence
        if tags is not None:
            norm_tags: list[str] = []
            for raw_tag in tags:
                t = str(raw_tag or "").strip().lower()
                if t and t not in norm_tags:
                    norm_tags.append(t)
            task.tags_json = json.dumps(norm_tags)
        if source_status is not None:
            task.source_status = source_status
        if source_message_id is not None:
            task.source_message_id = source_message_id

        if dep_uuids is not None:
            _replace_task_dependencies(session, parsed_id, dep_uuids)

        task.updated_at = utcnow()
        session.flush()
        return _serialize_task_with_deps(session, task), overlap_info, "ok"


def complete_task_record(
    task_id: str,
    force: bool = False,
    tz_name: Optional[str] = None,
    user_id: str = "default_user",
    now_utc: Optional[datetime] = None,
) -> tuple[Optional[dict], str]:
    """
    Mark a task completed idempotently inside a single DB transaction.
    - Short-circuits immediately if task.status == 'completed'.
    - Rejects completion with code='blocked' if any dependency is incomplete unless force=True.
    - If recurrence != 'none', spawns the next anchored occurrence with spawned_from_task_id=task.id.
    Returns (payload_dict, code) where code is
      'ok' | 'already_completed' | 'blocked' | 'invalid_id' | 'not_found'.
    """
    parsed_id = parse_uuid(task_id)
    if parsed_id is None:
        return None, "invalid_id"

    with get_db_session() as session:
        task = session.query(Task).filter(Task.id == parsed_id).first()
        if not task:
            return None, "not_found"

        # 1. Idempotent short-circuit if already completed
        if task.status == TaskStatus.completed:
            return _serialize_task_with_deps(session, task), "already_completed"

        # 2. Enforce blocked-dependency invariant unless force=True
        if not force:
            incomplete_parents = (
                session.query(Task)
                .join(TaskDependency, TaskDependency.depends_on_task_id == Task.id)
                .filter(
                    and_(
                        TaskDependency.task_id == parsed_id,
                        Task.status != TaskStatus.completed,
                    )
                )
                .order_by(Task.title.asc())
                .all()
            )
            if incomplete_parents:
                return {
                    "task": _serialize_task_with_deps(session, task),
                    "blocking_tasks": [
                        {
                            "id": str(p.id),
                            "title": p.title,
                            "status": p.status.value if p.status else "pending",
                        }
                        for p in incomplete_parents
                    ],
                }, "blocked"

        # 3. Mark completed and spawn next anchored occurrence in the SAME transaction
        task.status = TaskStatus.completed
        task.updated_at = utcnow()

        spawned_dict: Optional[dict] = None
        norm_rec = validate_recurrence(task.recurrence)
        if norm_rec != "none":
            existing_spawned = (
                session.query(Task).filter(Task.spawned_from_task_id == task.id).first()
            )
            if existing_spawned is None:
                next_due_date, next_due_time = compute_next_due_schedule(
                    due_date_local=task.due_date,
                    due_time_local=task.due_time,
                    recurrence=norm_rec,
                    tz_name=tz_name,
                    user_id=user_id,
                    now_utc=now_utc,
                )
                next_task = Task(
                    title=task.title,
                    description=task.description,
                    due_date=next_due_date,
                    due_time=next_due_time,
                    duration_minutes=task.duration_minutes,
                    priority=task.priority,
                    status=TaskStatus.pending,
                    recurrence=norm_rec,
                    spawned_from_task_id=task.id,
                )
                session.add(next_task)
                session.flush()
                spawned_dict = _serialize_task_with_deps(session, next_task)
            else:
                spawned_dict = _serialize_task_with_deps(session, existing_spawned)

        session.flush()
        result = _serialize_task_with_deps(session, task)
        if spawned_dict is not None:
            result["spawned_task"] = spawned_dict
        return result, "ok"


def build_daily_snapshot(
    user_id: str = "default_user",
    tz_name: str = "Asia/Kolkata",
    now_utc: Optional[datetime] = None,
) -> str:
    """
    Build a compact daily summary of today's tasks, overdue items,
    blocked dependencies, and total scheduled minutes in the user's local timezone.
    """
    tz, resolved_tz_name = resolve_timezone(tz_name=tz_name, user_id=user_id)
    now_aware = now_utc or datetime.now(timezone.utc)
    if now_aware.tzinfo is None:
        now_aware = now_aware.replace(tzinfo=timezone.utc)
    now_local = now_aware.astimezone(tz)
    today_local = now_local.date()

    with get_db_session() as session:
        open_tasks = (
            session.query(Task)
            .filter(Task.status != TaskStatus.completed)
            .order_by(Task.due_date.asc().nullslast(), Task.due_time.asc().nullslast())
            .all()
        )

        # Map task_id -> list of incomplete parent titles
        dep_rows = (
            session.query(TaskDependency.task_id, Task.title, Task.status)
            .join(Task, TaskDependency.depends_on_task_id == Task.id)
            .filter(Task.status != TaskStatus.completed)
            .order_by(Task.title.asc())
            .all()
        )
        blocked_by: dict[uuid.UUID, list[str]] = {}
        for child_id, parent_title, parent_status in dep_rows:
            status_label = parent_status.value if parent_status else "pending"
            blocked_by.setdefault(child_id, []).append(f"{parent_title} ({status_label})")

        today_tasks = [t for t in open_tasks if t.due_date == today_local]
        overdue_tasks = [
            t for t in open_tasks if t.due_date is not None and t.due_date < today_local
        ]
        blocked_tasks = [t for t in open_tasks if t.id in blocked_by]

        total_minutes = sum(
            int(t.duration_minutes) if t.duration_minutes is not None else 0
            for t in today_tasks
        )

        lines = [f"Daily Snapshot ({today_local.isoformat()}, {resolved_tz_name}):"]
        lines.append(
            f"- Today ({len(today_tasks)} task(s), {total_minutes} min scheduled):"
        )
        if today_tasks:
            for t in today_tasks:
                time_label = t.due_time.strftime("%H:%M") if t.due_time else "unscheduled"
                dur_label = f"{t.duration_minutes}m" if t.duration_minutes is not None else "0m"
                prio_label = t.priority.value if t.priority else "medium"
                block_note = (
                    f" [blocked by: {', '.join(blocked_by[t.id])}]"
                    if t.id in blocked_by
                    else ""
                )
                lines.append(
                    f"  • {time_label} {t.title} ({dur_label}, {prio_label}){block_note}"
                )
        else:
            lines.append("  • None")

        lines.append(f"- Overdue ({len(overdue_tasks)}):")
        if overdue_tasks:
            for t in overdue_tasks:
                time_label = f" {t.due_time.strftime('%H:%M')}" if t.due_time else ""
                dur_label = f"{t.duration_minutes}m" if t.duration_minutes is not None else "0m"
                lines.append(
                    f"  • {t.due_date.isoformat()}{time_label} {t.title} ({dur_label})"
                )
        else:
            lines.append("  • None")

        lines.append(f"- Blocked Dependencies ({len(blocked_tasks)}):")
        if blocked_tasks:
            for t in blocked_tasks:
                lines.append(f"  • {t.title} <- waiting on: {', '.join(blocked_by[t.id])}")
        else:
            lines.append("  • None")

        return "\n".join(lines)


def get_proactive_signals(
    user_id: str = "default_user",
    tz_name: Optional[str] = None,
    now_utc: Optional[datetime] = None,
    overload_threshold_minutes: Optional[int] = None,
) -> dict:
    """
    Deterministically analyze open tasks for proactive briefing signals (0 LLM calls).
    Evaluates overdue deadlines, upcoming deadlines (today or next 24h),
    scheduled time overlaps (today/tomorrow), and daily workload overload.
    """
    scoped_user_id = (user_id or "default_user").strip() or "default_user"
    tz, resolved_tz_name = resolve_timezone(tz_name=tz_name, user_id=scoped_user_id)

    now_aware = now_utc or datetime.now(timezone.utc)
    if now_aware.tzinfo is None:
        now_aware = now_aware.replace(tzinfo=timezone.utc)
    now_local = now_aware.astimezone(tz)
    local_date = now_local.date()
    tomorrow_local = local_date + timedelta(days=1)
    next_24h_local = now_local + timedelta(hours=24)

    threshold = max(
        1,
        int(
            overload_threshold_minutes
            if overload_threshold_minutes is not None
            else PROACTIVE_OVERLOAD_THRESHOLD_MINUTES
        ),
    )

    with get_db_session() as session:
        open_tasks = (
            session.query(Task)
            .filter(Task.status != TaskStatus.completed)
            .order_by(
                Task.due_date.asc().nullslast(),
                Task.due_time.asc().nullslast(),
                Task.id.asc(),
            )
            .all()
        )

        overdue_tasks: list[dict] = []
        upcoming_deadlines: list[dict] = []
        scheduled_intervals: list[tuple[datetime, datetime, Task]] = []
        today_total_minutes = 0
        tomorrow_total_minutes = 0

        for task in open_tasks:
            sched_start: Optional[datetime] = None
            sched_end: Optional[datetime] = None
            sched_start_iso: Optional[str] = None
            sched_end_iso: Optional[str] = None

            if task.due_date is not None and task.due_time is not None:
                sched_start = datetime.combine(task.due_date, task.due_time, tzinfo=tz)
                duration = (
                    max(1, int(task.duration_minutes))
                    if task.duration_minutes is not None
                    else 60
                )
                sched_end = sched_start + timedelta(minutes=duration)
                sched_start_iso = sched_start.isoformat()
                sched_end_iso = sched_end.isoformat()

            task_payload = {
                "task_id": str(task.id),
                "title": task.title,
                "due_date": task.due_date.isoformat() if task.due_date else None,
                "due_time": task.due_time.strftime("%H:%M") if task.due_time else None,
                "scheduled_start": sched_start_iso,
                "scheduled_end": sched_end_iso,
                "duration_minutes": (
                    int(task.duration_minutes) if task.duration_minutes is not None else None
                ),
                "priority": task.priority.value if task.priority else "medium",
                "status": task.status.value if task.status else "pending",
            }

            if task.due_date is not None:
                if task.due_date < local_date:
                    overdue_tasks.append(task_payload)
                elif task.due_date == local_date or (
                    task.due_date > local_date
                    and sched_start is not None
                    and sched_start <= next_24h_local
                ):
                    upcoming_deadlines.append(task_payload)

                if task.due_date == local_date:
                    today_total_minutes += (
                        int(task.duration_minutes) if task.duration_minutes is not None else 0
                    )
                elif task.due_date == tomorrow_local:
                    tomorrow_total_minutes += (
                        int(task.duration_minutes) if task.duration_minutes is not None else 0
                    )

                if (
                    task.due_date in (local_date, tomorrow_local)
                    and sched_start is not None
                    and sched_end is not None
                ):
                    scheduled_intervals.append((sched_start, sched_end, task))

        scheduled_intervals.sort(key=lambda item: (item[0], str(item[2].id)))
        overlaps: list[dict] = []
        today_has_overlap = False
        tomorrow_has_overlap = False

        for i in range(len(scheduled_intervals)):
            a_start, a_end, a_task = scheduled_intervals[i]
            for j in range(i + 1, len(scheduled_intervals)):
                b_start, b_end, b_task = scheduled_intervals[j]
                if b_start >= a_end:
                    break
                if a_start < b_end and b_start < a_end:
                    overlap_start = max(a_start, b_start)
                    overlap_end = min(a_end, b_end)
                    overlap_date = overlap_start.date()
                    if (
                        overlap_date == local_date
                        or a_task.due_date == local_date
                        or b_task.due_date == local_date
                    ):
                        today_has_overlap = True
                    if (
                        overlap_date == tomorrow_local
                        or a_task.due_date == tomorrow_local
                        or b_task.due_date == tomorrow_local
                    ):
                        tomorrow_has_overlap = True

                    overlaps.append(
                        {
                            "task_a_id": str(a_task.id),
                            "task_b_id": str(b_task.id),
                            "task_a_title": a_task.title,
                            "task_b_title": b_task.title,
                            "date": overlap_date.isoformat(),
                            "start": overlap_start.isoformat(),
                            "end": overlap_end.isoformat(),
                        }
                    )

    today_workload = {
        "total_minutes": today_total_minutes,
        "threshold_minutes": threshold,
        "is_overloaded": (today_total_minutes > threshold) or today_has_overlap,
    }
    tomorrow_workload = {
        "total_minutes": tomorrow_total_minutes,
        "threshold_minutes": threshold,
        "is_overloaded": (tomorrow_total_minutes > threshold) or tomorrow_has_overlap,
    }

    has_signals = bool(
        overdue_tasks
        or upcoming_deadlines
        or overlaps
        or today_workload["is_overloaded"]
        or tomorrow_workload["is_overloaded"]
    )

    signal_items_for_hash = [
        {
            "signal_type": "overdue",
            "task_id": item["task_id"],
            "due_date": item["due_date"],
            "scheduled_start": item["scheduled_start"],
            "scheduled_end": item["scheduled_end"],
            "status": item["status"],
        }
        for item in overdue_tasks
    ] + [
        {
            "signal_type": "upcoming_deadline",
            "task_id": item["task_id"],
            "due_date": item["due_date"],
            "scheduled_start": item["scheduled_start"],
            "scheduled_end": item["scheduled_end"],
            "status": item["status"],
        }
        for item in upcoming_deadlines
    ]
    signal_items_for_hash.sort(
        key=lambda x: (
            x["signal_type"],
            x["task_id"],
            x["due_date"] or "",
            x["scheduled_start"] or "",
            x["scheduled_end"] or "",
            x["status"],
        )
    )

    overlap_pairs_for_hash = sorted(
        (
            {
                "task_a_id": o["task_a_id"],
                "task_b_id": o["task_b_id"],
                "start": o["start"],
                "end": o["end"],
            }
            for o in overlaps
        ),
        key=lambda x: (x["task_a_id"], x["task_b_id"], x["start"], x["end"]),
    )

    canonical_payload = {
        "local_date": local_date.isoformat(),
        "signals": signal_items_for_hash,
        "overlaps": overlap_pairs_for_hash,
        "today_workload": {
            "total_minutes": today_workload["total_minutes"],
            "is_overloaded": today_workload["is_overloaded"],
        },
        "tomorrow_workload": {
            "total_minutes": tomorrow_workload["total_minutes"],
            "is_overloaded": tomorrow_workload["is_overloaded"],
        },
    }
    signal_fingerprint = hashlib.sha256(
        json.dumps(canonical_payload, sort_keys=True, separators=(",", ":")).encode("utf-8")
    ).hexdigest()

    return {
        "has_signals": has_signals,
        "signal_fingerprint": signal_fingerprint,
        "local_date": local_date.isoformat(),
        "timezone": resolved_tz_name,
        "overdue_tasks": overdue_tasks,
        "upcoming_deadlines": upcoming_deadlines,
        "overlaps": overlaps,
        "today_workload": today_workload,
        "tomorrow_workload": tomorrow_workload,
    }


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


# ---------------------------------------------------------------------------
# Long-Term User Memory Helpers
# ---------------------------------------------------------------------------
def normalize_memory_key(key: str) -> str:
    """Normalize a memory key to lowercase snake_case, max 120 characters."""
    if not isinstance(key, str):
        return ""
    cleaned = re.sub(r"[^a-z0-9]+", "_", key.strip().lower()).strip("_")
    return cleaned[:120].strip("_")


def validate_memory_category(category: str) -> str:
    """Validate and normalize memory category against ALLOWED_MEMORY_CATEGORIES."""
    if not isinstance(category, str):
        raise ValueError("Memory category must be a string")
    normalized = category.strip().lower()
    if normalized not in ALLOWED_MEMORY_CATEGORIES:
        allowed = ", ".join(sorted(ALLOWED_MEMORY_CATEGORIES))
        raise ValueError(f"Invalid memory category '{category}'. Allowed: {allowed}")
    return normalized


def upsert_memory(
    category: str,
    key: str,
    content: str,
    source: str = "explicit",
    user_id: str = "default_user",
) -> dict:
    """Insert or update a user memory by (user_id, normalized_key)."""
    norm_category = validate_memory_category(category)
    norm_key = normalize_memory_key(key)
    if not norm_key:
        raise ValueError("Memory key cannot be empty after normalization")

    clean_content = (content or "").strip()
    if not clean_content:
        raise ValueError("Memory content cannot be empty")

    clean_source = (source or "explicit").strip().lower()
    if clean_source not in ALLOWED_MEMORY_SOURCES:
        raise ValueError(f"Invalid memory source '{source}'")

    scoped_user_id = (user_id or "default_user").strip() or "default_user"

    with get_db_session() as session:
        existing = (
            session.query(UserMemory)
            .filter(
                and_(
                    UserMemory.user_id == scoped_user_id,
                    UserMemory.key == norm_key,
                )
            )
            .first()
        )
        if existing:
            existing.category = norm_category
            existing.content = clean_content
            existing.source = clean_source
            existing.updated_at = utcnow()
            session.flush()
            return existing.to_dict()

        record = UserMemory(
            user_id=scoped_user_id,
            category=norm_category,
            key=norm_key,
            content=clean_content,
            source=clean_source,
        )
        session.add(record)
        session.flush()
        return record.to_dict()


def update_memory(
    memory_id: str,
    content: Optional[str] = None,
    category: Optional[str] = None,
    user_id: str = "default_user",
) -> Optional[dict]:
    """Update an existing memory record by UUID, scoped to user_id."""
    parsed_id = parse_uuid(memory_id)
    if parsed_id is None:
        raise ValueError("Invalid memory ID")

    norm_category: Optional[str] = None
    if category is not None:
        norm_category = validate_memory_category(category)

    clean_content: Optional[str] = None
    if content is not None:
        clean_content = content.strip()
        if not clean_content:
            raise ValueError("Memory content cannot be empty")

    scoped_user_id = (user_id or "default_user").strip() or "default_user"

    with get_db_session() as session:
        record = (
            session.query(UserMemory)
            .filter(
                and_(
                    UserMemory.id == parsed_id,
                    UserMemory.user_id == scoped_user_id,
                )
            )
            .first()
        )
        if not record:
            return None

        if clean_content is not None:
            record.content = clean_content
        if norm_category is not None:
            record.category = norm_category
        record.updated_at = utcnow()
        session.flush()
        return record.to_dict()


def list_memories(
    category: Optional[str] = None,
    query: Optional[str] = None,
    limit: int = 100,
    offset: int = 0,
    user_id: str = "default_user",
) -> list[dict]:
    """List user memories filtered by category/search query, ordered by most recently updated."""
    scoped_user_id = (user_id or "default_user").strip() or "default_user"
    norm_category: Optional[str] = None
    if category is not None and category.strip():
        norm_category = validate_memory_category(category)

    with get_db_session() as session:
        q = session.query(UserMemory).filter(UserMemory.user_id == scoped_user_id)

        if norm_category is not None:
            q = q.filter(UserMemory.category == norm_category)

        if query is not None and query.strip():
            pattern = f"%{query.strip()}%"
            q = q.filter(
                or_(
                    UserMemory.key.ilike(pattern),
                    UserMemory.content.ilike(pattern),
                    UserMemory.category.ilike(pattern),
                )
            )

        q = q.order_by(UserMemory.updated_at.desc(), UserMemory.created_at.desc())
        q = q.offset(max(0, int(offset))).limit(max(1, min(int(limit), 500)))
        return [m.to_dict() for m in q.all()]


def delete_memory(memory_id_or_key: str, user_id: str = "default_user") -> bool:
    """Delete a user memory by UUID or normalized key, scoped to user_id."""
    if not memory_id_or_key or not str(memory_id_or_key).strip():
        return False

    scoped_user_id = (user_id or "default_user").strip() or "default_user"
    parsed_id = parse_uuid(memory_id_or_key)

    with get_db_session() as session:
        if parsed_id is not None:
            record = (
                session.query(UserMemory)
                .filter(
                    and_(
                        UserMemory.id == parsed_id,
                        UserMemory.user_id == scoped_user_id,
                    )
                )
                .first()
            )
        else:
            norm_key = normalize_memory_key(str(memory_id_or_key))
            if not norm_key:
                return False
            record = (
                session.query(UserMemory)
                .filter(
                    and_(
                        UserMemory.key == norm_key,
                        UserMemory.user_id == scoped_user_id,
                    )
                )
                .first()
            )

        if not record:
            return False

        session.delete(record)
        return True


def _render_memory_groups(grouped: dict[str, list[str]]) -> str:
    """Render category-grouped memory lines into a compact prompt block."""
    sections: list[str] = []
    for cat, items in grouped.items():
        sections.append(f"[{cat}]\n" + "\n".join(items))
    return "\n".join(sections)


def get_memory_summary(user_id: str = "default_user", max_chars: int = 1500) -> str:
    """Return a compact, category-grouped summary of recent memories within max_chars."""
    if max_chars <= 0:
        return ""

    memories = list_memories(limit=500, user_id=user_id)
    if not memories:
        return ""

    grouped: dict[str, list[str]] = {}
    for mem in memories:
        cat = mem["category"]
        line = f"- {mem['key']}: {mem['content']}"
        bucket = grouped.setdefault(cat, [])
        bucket.append(line)

        candidate = _render_memory_groups(grouped)
        if len(candidate) > max_chars:
            bucket.pop()
            if not bucket:
                del grouped[cat]
            break

    return _render_memory_groups(grouped)


# ---------------------------------------------------------------------------
# LLM Router Preferences Persistence
# ---------------------------------------------------------------------------
def save_llm_router_preferences(
    *,
    pool_orders: Optional[dict[str, list[str]]] = None,
    strategy: Optional[str] = None,
) -> None:
    """Persist LLM pool ordering and/or routing strategy to the database."""
    entries: dict[str, str] = {}
    for pool_name, ordered_ids in (pool_orders or {}).items():
        if pool_name in ("chat", "memory") and isinstance(ordered_ids, list):
            entries[f"pool_order:{pool_name}"] = json.dumps(
                [str(item) for item in ordered_ids]
            )
    if strategy in ("priority", "round_robin"):
        entries["strategy"] = json.dumps(strategy)

    if not entries:
        return

    with get_db_session() as session:
        now = utcnow()
        for pref_key, value_json in entries.items():
            record = session.get(LLMRouterPreference, pref_key)
            if record is None:
                session.add(
                    LLMRouterPreference(
                        key=pref_key,
                        value_json=value_json,
                        updated_at=now,
                    )
                )
            else:
                record.value_json = value_json
                record.updated_at = now


def load_llm_router_preferences() -> dict[str, object]:
    """Load persisted LLM pool ordering and routing strategy from the database."""
    pool_orders: dict[str, list[str]] = {}
    strategy: Optional[str] = None

    with get_db_session() as session:
        rows = session.query(LLMRouterPreference).all()
        for row in rows:
            try:
                parsed = json.loads(row.value_json)
            except Exception:
                continue
            if row.key.startswith("pool_order:"):
                pool_name = row.key.split(":", 1)[1]
                if pool_name in ("chat", "memory") and isinstance(parsed, list):
                    pool_orders[pool_name] = [
                        str(item) for item in parsed if isinstance(item, str)
                    ]
            elif row.key == "strategy" and parsed in ("priority", "round_robin"):
                strategy = str(parsed)

    return {"pool_orders": pool_orders, "strategy": strategy}


def clear_llm_router_preferences() -> None:
    """Delete all persisted LLM router preferences."""
    with get_db_session() as session:
        session.query(LLMRouterPreference).delete()


# ---------------------------------------------------------------------------
# Wellness Utilities: JSON, Timezone Boundaries, Units & Region Resolution
# ---------------------------------------------------------------------------
def _safe_json_loads(raw: Optional[str], default: Any) -> Any:
    """Parse JSON safely, returning `default` on empty or malformed values."""
    if not raw or not isinstance(raw, str):
        return default
    try:
        return json.loads(raw)
    except Exception:
        return default


def _scope_user_id(user_id: Optional[str]) -> str:
    return (user_id or "default_user").strip() or "default_user"


def _ensure_user_exists(session: Session, user_id: str) -> str:
    """Ensure the anchor User row exists so foreign-keyed inserts succeed in tests and live DB."""
    scoped = _scope_user_id(user_id)
    if session.get(User, scoped) is None:
        session.add(User(id=scoped))
        session.flush()
    return scoped


def get_local_day_bounds(
    tz_name: Optional[str] = None,
    target_date: Optional[date | str] = None,
    user_id: str = "default_user",
    now_utc: Optional[datetime] = None,
) -> tuple[datetime, datetime, date, str]:
    """Return (start_utc_naive, end_utc_naive, local_date, resolved_tz_name) for a local calendar day."""
    tz, resolved_tz_name = resolve_timezone(tz_name=tz_name, user_id=_scope_user_id(user_id))
    if isinstance(target_date, str):
        local_date = parse_due_date(target_date.strip()) or datetime.now(timezone.utc).astimezone(tz).date()
    elif isinstance(target_date, date):
        local_date = target_date
    else:
        now_aware = now_utc or datetime.now(timezone.utc)
        if now_aware.tzinfo is None:
            now_aware = now_aware.replace(tzinfo=timezone.utc)
        local_date = now_aware.astimezone(tz).date()

    start_local = datetime.combine(local_date, time.min, tzinfo=tz)
    end_local = start_local + timedelta(days=1)
    start_utc = start_local.astimezone(timezone.utc).replace(tzinfo=None)
    end_utc = end_local.astimezone(timezone.utc).replace(tzinfo=None)
    return start_utc, end_utc, local_date, resolved_tz_name


def parse_logged_at(
    value: Optional[datetime | str] = None,
    *,
    tz_name: Optional[str] = None,
    user_id: str = "default_user",
) -> datetime:
    """Parse an ISO timestamp or YYYY-MM-DD into naive UTC for storage."""
    if value is None or (isinstance(value, str) and not value.strip()):
        return utcnow()
    if isinstance(value, datetime):
        if value.tzinfo is not None:
            return value.astimezone(timezone.utc).replace(tzinfo=None)
        tz, _ = resolve_timezone(tz_name=tz_name, user_id=_scope_user_id(user_id))
        return value.replace(tzinfo=tz).astimezone(timezone.utc).replace(tzinfo=None)

    raw = str(value).strip()
    tz, _ = resolve_timezone(tz_name=tz_name, user_id=_scope_user_id(user_id))
    if re.fullmatch(r"\d{4}-\d{2}-\d{2}", raw):
        parsed_date = datetime.strptime(raw, "%Y-%m-%d").date()
        local_dt = datetime.combine(parsed_date, time(12, 0), tzinfo=tz)
        return local_dt.astimezone(timezone.utc).replace(tzinfo=None)

    normalized_iso = raw[:-1] + "+00:00" if raw.endswith("Z") else raw
    parsed_dt = datetime.fromisoformat(normalized_iso)
    if parsed_dt.tzinfo is None:
        parsed_dt = parsed_dt.replace(tzinfo=tz)
    return parsed_dt.astimezone(timezone.utc).replace(tzinfo=None)


def _utc_naive_to_local_date(dt: datetime, tz: ZoneInfo) -> date:
    """Convert a naive UTC datetime to a local calendar date in `tz`."""
    aware = dt.replace(tzinfo=timezone.utc) if dt.tzinfo is None else dt
    return aware.astimezone(tz).date()


CANONICAL_METRIC_UNITS: dict[str, str] = {
    "weight": "kg",
    "body_fat": "%",
    "hr_resting": "bpm",
    "sleep_hours": "hrs",
    "sleep_quality": "score",
    "water_ml": "ml",
    "steps": "steps",
    "distance": "km",
    "energy_score": "score",
    "fatigue_score": "score",
    "soreness_score": "score",
}

METRIC_AGGREGATION_MODE: dict[str, str] = {
    "weight": "latest",
    "body_fat": "latest",
    "hr_resting": "latest",
    "energy_score": "latest",
    "fatigue_score": "latest",
    "soreness_score": "latest",
    "sleep_quality": "latest",
    "water_ml": "sum",
    "sleep_hours": "sum_wake_date",
    "steps": "steps_hybrid",
    "distance": "sum",
}

ALLOWED_METRIC_MEASUREMENT_TYPES = frozenset({"point", "cumulative", "incremental"})


def normalize_distance_to_km(value: float, unit: Optional[str] = "km") -> float:
    """Normalize distance values (`mi`, `m`, `km`) to canonical kilometers."""
    raw_unit = (unit or "km").strip().lower()
    if raw_unit in ("mi", "mile", "miles"):
        return round(float(value) * 1.609344, 3)
    if raw_unit in ("m", "meter", "meters", "metre", "metres"):
        return round(float(value) / 1000.0, 3)
    return round(float(value), 3)


def normalize_metric_unit(
    metric_type: str,
    value: float,
    unit: Optional[str] = None,
) -> tuple[float, str]:
    """Normalize incoming metric values/units into canonical metric storage units."""
    mtype = (metric_type or "").strip().lower()
    raw_unit = (unit or "").strip().lower()
    val = float(value)

    if mtype == "weight" or raw_unit in ("lbs", "lb", "pound", "pounds", "kg", "kgs", "kilogram", "kilograms"):
        if raw_unit in ("lbs", "lb", "pound", "pounds"):
            return round(val * 0.45359237, 2), "kg"
        return round(val, 2), "kg"

    if mtype == "distance" or raw_unit in ("mi", "mile", "miles"):
        return normalize_distance_to_km(val, raw_unit or "km"), "km"

    if mtype == "water_ml" or raw_unit in ("ml", "l", "liter", "liters", "litre", "litres", "fl oz", "fl_oz", "oz", "cup", "cups"):
        if raw_unit in ("l", "liter", "liters", "litre", "litres"):
            return round(val * 1000.0, 1), "ml"
        if raw_unit in ("fl oz", "fl_oz", "oz"):
            return round(val * 29.5735296, 1), "ml"
        if raw_unit in ("cup", "cups"):
            return round(val * 240.0, 1), "ml"
        return round(val, 1), "ml"

    if mtype == "sleep_hours":
        if raw_unit in ("min", "mins", "minute", "minutes"):
            return round(val / 60.0, 2), "hrs"
        return round(val, 2), "hrs"

    canonical_unit = CANONICAL_METRIC_UNITS.get(mtype)
    if canonical_unit:
        return round(val, 2), canonical_unit
    return round(val, 2), (raw_unit or "unit")


_COUNTRY_METADATA: dict[str, dict[str, str]] = {
    "IN": {"country_name": "India", "off_country_tag": "india", "cuisine_region": "indian"},
    "US": {"country_name": "United States", "off_country_tag": "united-states", "cuisine_region": "american"},
    "GB": {"country_name": "United Kingdom", "off_country_tag": "united-kingdom", "cuisine_region": "british"},
    "CA": {"country_name": "Canada", "off_country_tag": "canada", "cuisine_region": "north_american"},
    "AU": {"country_name": "Australia", "off_country_tag": "australia", "cuisine_region": "australian"},
    "SG": {"country_name": "Singapore", "off_country_tag": "singapore", "cuisine_region": "southeast_asian"},
    "DE": {"country_name": "Germany", "off_country_tag": "germany", "cuisine_region": "european"},
    "FR": {"country_name": "France", "off_country_tag": "france", "cuisine_region": "french"},
    "JP": {"country_name": "Japan", "off_country_tag": "japan", "cuisine_region": "japanese"},
}

_COUNTRY_ALIASES: dict[str, str] = {
    "india": "IN",
    "in": "IN",
    "bharat": "IN",
    "united states": "US",
    "united states of america": "US",
    "usa": "US",
    "us": "US",
    "united kingdom": "GB",
    "uk": "GB",
    "gb": "GB",
    "great britain": "GB",
    "england": "GB",
    "canada": "CA",
    "ca": "CA",
    "australia": "AU",
    "au": "AU",
    "singapore": "SG",
    "sg": "SG",
    "germany": "DE",
    "de": "DE",
    "france": "FR",
    "fr": "FR",
    "japan": "JP",
    "jp": "JP",
}

_KNOWN_CITY_COUNTRIES: dict[str, str] = {
    "bengaluru": "IN",
    "bangalore": "IN",
    "mumbai": "IN",
    "bombay": "IN",
    "delhi": "IN",
    "new delhi": "IN",
    "hyderabad": "IN",
    "chennai": "IN",
    "madras": "IN",
    "pune": "IN",
    "kolkata": "IN",
    "calcutta": "IN",
    "ahmedabad": "IN",
    "jaipur": "IN",
    "kochi": "IN",
    "chandigarh": "IN",
    "london": "GB",
    "manchester": "GB",
    "new york": "US",
    "nyc": "US",
    "san francisco": "US",
    "seattle": "US",
    "chicago": "US",
    "boston": "US",
    "austin": "US",
    "los angeles": "US",
    "toronto": "CA",
    "vancouver": "CA",
    "sydney": "AU",
    "melbourne": "AU",
    "singapore": "SG",
    "tokyo": "JP",
    "paris": "FR",
    "berlin": "DE",
}

_TZ_COUNTRY_MAP: dict[str, str] = {
    "Asia/Kolkata": "IN",
    "Asia/Calcutta": "IN",
    "America/New_York": "US",
    "America/Chicago": "US",
    "America/Denver": "US",
    "America/Los_Angeles": "US",
    "Europe/London": "GB",
    "America/Toronto": "CA",
    "America/Vancouver": "CA",
    "Australia/Sydney": "AU",
    "Australia/Melbourne": "AU",
    "Asia/Singapore": "SG",
    "Asia/Tokyo": "JP",
    "Europe/Paris": "FR",
    "Europe/Berlin": "DE",
}

_LOCATION_PREFIX_RE = re.compile(
    r"^\s*(?:lives?\s+in|based\s+in|located\s+in|resides?\s+in|from|city\s*:|country\s*:|location\s*:)\s*",
    re.IGNORECASE,
)


def _clean_location_text(raw: str) -> str:
    cleaned = _LOCATION_PREFIX_RE.sub("", (raw or "").strip())
    return cleaned.strip(" .")


def _lookup_country_code(country_text: Optional[str]) -> Optional[str]:
    if not country_text:
        return None
    norm = re.sub(r"\s+", " ", country_text.strip().lower()).strip(" .")
    return _COUNTRY_ALIASES.get(norm)


def resolve_user_region(
    user_id: str = "default_user",
    tz_name: Optional[str] = None,
) -> dict[str, Any]:
    """Resolve user's region with explicit priority and `location_confidence` without guessing cities."""
    scoped_user_id = _scope_user_id(user_id)
    memories = list_memories(limit=200, user_id=scoped_user_id)

    raw_city: Optional[str] = None
    raw_country: Optional[str] = None
    explicit_tz_mem: Optional[str] = None

    for mem in memories:
        key = (mem.get("key") or "").strip().lower()
        content = (mem.get("content") or "").strip()
        if not content:
            continue

        if key in ("timezone", "user_timezone", "time_zone"):
            if explicit_tz_mem is None:
                explicit_tz_mem = content
            continue

        if key in ("location_city", "city", "home_city", "user_city", "location", "user_location"):
            cleaned = _clean_location_text(content)
            if not cleaned:
                continue
            if "," in cleaned:
                parts = [p.strip() for p in cleaned.split(",") if p.strip()]
                if len(parts) >= 2:
                    possible_country = _lookup_country_code(parts[-1])
                    if possible_country or raw_country is None:
                        raw_city = raw_city or parts[0]
                        raw_country = raw_country or parts[-1]
                        continue
            maybe_country_only = _lookup_country_code(cleaned)
            if key in ("location", "user_location") and maybe_country_only:
                raw_country = raw_country or cleaned
            elif raw_city is None:
                raw_city = cleaned
        elif key in ("location_country", "country", "user_country"):
            cleaned = _clean_location_text(content)
            if cleaned and raw_country is None:
                raw_country = cleaned

    _, resolved_tz_name = resolve_timezone(tz_name=tz_name, user_id=scoped_user_id)

    city: Optional[str] = None
    country_code: Optional[str] = None
    country_name: Optional[str] = None
    off_country_tag: Optional[str] = None
    cuisine_region = "general"
    location_confidence = "unknown"

    if raw_city and raw_country:
        city = raw_city
        country_code = _lookup_country_code(raw_country)
        if country_code and country_code in _COUNTRY_METADATA:
            meta = _COUNTRY_METADATA[country_code]
            country_name = meta["country_name"]
            off_country_tag = meta["off_country_tag"]
            cuisine_region = meta["cuisine_region"]
        else:
            country_name = raw_country
            off_country_tag = raw_country.lower().replace(" ", "-")
        location_confidence = "explicit"
    elif raw_country and not raw_city:
        country_code = _lookup_country_code(raw_country)
        if country_code and country_code in _COUNTRY_METADATA:
            meta = _COUNTRY_METADATA[country_code]
            country_name = meta["country_name"]
            off_country_tag = meta["off_country_tag"]
            cuisine_region = meta["cuisine_region"]
        else:
            country_name = raw_country
            off_country_tag = raw_country.lower().replace(" ", "-")
        location_confidence = "explicit_country_only"
    elif raw_city and not raw_country:
        city = raw_city
        inferred_code = _KNOWN_CITY_COUNTRIES.get(raw_city.strip().lower())
        if inferred_code and inferred_code in _COUNTRY_METADATA:
            country_code = inferred_code
            meta = _COUNTRY_METADATA[inferred_code]
            country_name = meta["country_name"]
            off_country_tag = meta["off_country_tag"]
            cuisine_region = meta["cuisine_region"]
        location_confidence = "geocoded"
    else:
        # Timezone weak country fallback ONLY when explicitly stored or passed, never inventing a city
        tz_source = (tz_name or explicit_tz_mem or "").strip()
        tz_country_code = _TZ_COUNTRY_MAP.get(tz_source)
        if tz_country_code and tz_country_code in _COUNTRY_METADATA:
            country_code = tz_country_code
            meta = _COUNTRY_METADATA[tz_country_code]
            country_name = meta["country_name"]
            off_country_tag = meta["off_country_tag"]
            cuisine_region = meta["cuisine_region"]
            location_confidence = "timezone_fallback"

    return {
        "city": city,
        "country_code": country_code,
        "country_name": country_name,
        "off_country_tag": off_country_tag,
        "timezone": resolved_tz_name,
        "cuisine_region": cuisine_region,
        "unit_system": "metric",
        "location_confidence": location_confidence,
    }


def get_wellness_context_summary(user_id: str = "default_user") -> str:
    """
    Build Level 1 compact, non-sensitive wellness context for prompt injection.
    Omits vitals, weights, macros, workouts, and condition specifics (retrieved on demand as Level 2).
    """
    scoped_user_id = _scope_user_id(user_id)
    region = resolve_user_region(user_id=scoped_user_id)

    with get_db_session() as session:
        profile = (
            session.query(UserHealthProfile)
            .filter(UserHealthProfile.user_id == scoped_user_id)
            .first()
        )
        active_cond_count = (
            session.query(UserCondition)
            .filter(
                and_(
                    UserCondition.user_id == scoped_user_id,
                    UserCondition.status == "active",
                )
            )
            .count()
        )
        has_profile = profile is not None
        dietary_prefs: list[str] = []
        if profile is not None:
            raw_prefs = _safe_json_loads(profile.dietary_preferences, [])
            if isinstance(raw_prefs, list):
                dietary_prefs = [str(p).strip() for p in raw_prefs if str(p).strip()]

    region_parts = [p for p in (region.get("city"), region.get("country_name")) if p]
    region_label = ", ".join(region_parts) if region_parts else "unknown"
    prefs_label = ", ".join(dietary_prefs) if dietary_prefs else "none"
    has_conditions = active_cond_count > 0

    return (
        "Wellness Profile (Level 1 Summary):\n"
        f"- Region: {region_label} (location_confidence={region['location_confidence']}, "
        f"timezone={region['timezone']})\n"
        "- Units: metric (kg, km, g, ml, kcal)\n"
        f"- Profile flags: has_health_profile={str(has_profile).lower()}, "
        f"dietary_preferences={prefs_label}, "
        f"has_active_conditions={str(has_conditions).lower()} (active_count={active_cond_count})"
    )


# ---------------------------------------------------------------------------
# Shared Wellness Service Functions (User-Scoped CRUD & Aggregation)
# ---------------------------------------------------------------------------
def get_health_profile(user_id: str = "default_user") -> Optional[dict[str, Any]]:
    """Return the user's UserHealthProfile dict, or None if not created yet."""
    scoped_user_id = _scope_user_id(user_id)
    with get_db_session() as session:
        row = (
            session.query(UserHealthProfile)
            .filter(UserHealthProfile.user_id == scoped_user_id)
            .first()
        )
        return row.to_dict() if row else None


def upsert_health_profile(
    user_id: str = "default_user",
    *,
    age: Optional[int] = None,
    sex: Optional[str] = None,
    height_cm: Optional[float] = None,
    activity_level: Optional[str] = None,
    goal: Optional[str] = None,
    dietary_preferences: Optional[list[str]] = None,
    allergies: Optional[list[str]] = None,
    water_target_ml: Optional[int] = None,
    sleep_target_hrs: Optional[float] = None,
    weekly_workout_days: Optional[int] = None,
) -> dict[str, Any]:
    """Create or update the single UserHealthProfile for `user_id`."""
    scoped_user_id = _scope_user_id(user_id)
    if goal is not None and goal.strip():
        norm_goal = goal.strip().lower()
        if norm_goal not in ("lose", "maintain", "gain"):
            raise ValueError("goal must be one of 'lose', 'maintain', or 'gain'.")
    else:
        norm_goal = None

    with get_db_session() as session:
        _ensure_user_exists(session, scoped_user_id)
        profile = (
            session.query(UserHealthProfile)
            .filter(UserHealthProfile.user_id == scoped_user_id)
            .first()
        )
        if profile is None:
            profile = UserHealthProfile(user_id=scoped_user_id)
            session.add(profile)

        if age is not None:
            profile.age = int(age)
        if sex is not None and sex.strip():
            profile.sex = sex.strip().lower()
        if height_cm is not None:
            profile.height_cm = float(height_cm)
        if activity_level is not None and activity_level.strip():
            profile.activity_level = activity_level.strip().lower()
        if norm_goal is not None:
            profile.goal = norm_goal
        if dietary_preferences is not None:
            cleaned_prefs = [str(p).strip().lower() for p in dietary_preferences if str(p).strip()]
            profile.dietary_preferences = json.dumps(cleaned_prefs)
        if allergies is not None:
            cleaned_allergies = [str(a).strip().lower() for a in allergies if str(a).strip()]
            profile.allergies = json.dumps(cleaned_allergies)
        if water_target_ml is not None:
            profile.water_target_ml = max(250, int(water_target_ml))
        if sleep_target_hrs is not None:
            profile.sleep_target_hrs = max(3.0, min(16.0, float(sleep_target_hrs)))
        if weekly_workout_days is not None:
            profile.weekly_workout_days = max(0, min(7, int(weekly_workout_days)))

        profile.updated_at = utcnow()
        session.flush()
        return profile.to_dict()


def list_user_conditions(
    user_id: str = "default_user",
    status: Optional[str] = None,
) -> list[dict[str, Any]]:
    """List user-scoped health conditions."""
    scoped_user_id = _scope_user_id(user_id)
    with get_db_session() as session:
        q = session.query(UserCondition).filter(UserCondition.user_id == scoped_user_id)
        if status and status.strip():
            q = q.filter(UserCondition.status == status.strip().lower())
        rows = q.order_by(UserCondition.updated_at.desc(), UserCondition.created_at.desc()).all()
        return [r.to_dict() for r in rows]


def create_or_update_user_condition(
    user_id: str = "default_user",
    *,
    canonical_name: str,
    condition_key: Optional[str] = None,
    icd10_code: Optional[str] = None,
    status: str = "active",
    severity: Optional[str] = None,
    notes: Optional[str] = None,
    constraint_tags: Optional[dict[str, Any]] = None,
    medlineplus_summary: Optional[str] = None,
    medlineplus_url: Optional[str] = None,
) -> dict[str, Any]:
    """Upsert a user-scoped UserCondition by (user_id, canonical_name/condition_key)."""
    scoped_user_id = _scope_user_id(user_id)
    clean_name = (canonical_name or "").strip()
    if not clean_name:
        raise ValueError("canonical_name cannot be empty.")
    norm_status = (status or "active").strip().lower()
    if norm_status not in ("active", "resolved"):
        raise ValueError("status must be 'active' or 'resolved'.")

    with get_db_session() as session:
        _ensure_user_exists(session, scoped_user_id)
        q = session.query(UserCondition).filter(UserCondition.user_id == scoped_user_id)
        existing = None
        if condition_key and condition_key.strip():
            existing = q.filter(UserCondition.condition_key == condition_key.strip().lower()).first()
        if existing is None:
            existing = q.filter(UserCondition.canonical_name.ilike(clean_name)).first()

        now = utcnow()
        if existing is None:
            existing = UserCondition(
                user_id=scoped_user_id,
                canonical_name=clean_name,
                condition_key=condition_key.strip().lower() if condition_key else None,
                icd10_code=icd10_code,
                status=norm_status,
                severity=severity,
                notes=notes,
                constraint_tags=json.dumps(constraint_tags or {}),
                medlineplus_summary=medlineplus_summary,
                medlineplus_url=medlineplus_url,
                cached_at=now if (medlineplus_summary or medlineplus_url) else None,
            )
            session.add(existing)
        else:
            existing.canonical_name = clean_name
            if condition_key is not None:
                existing.condition_key = condition_key.strip().lower() or existing.condition_key
            if icd10_code is not None:
                existing.icd10_code = icd10_code
            existing.status = norm_status
            if severity is not None:
                existing.severity = severity
            if notes is not None:
                existing.notes = notes
            if constraint_tags is not None:
                existing.constraint_tags = json.dumps(constraint_tags)
            if medlineplus_summary is not None:
                existing.medlineplus_summary = medlineplus_summary
                existing.cached_at = now
            if medlineplus_url is not None:
                existing.medlineplus_url = medlineplus_url
                existing.cached_at = now
            existing.updated_at = now

        session.flush()
        return existing.to_dict()


def update_user_condition(
    condition_id: str,
    *,
    user_id: str = "default_user",
    status: Optional[str] = None,
    severity: Optional[str] = None,
    notes: Optional[str] = None,
) -> Optional[dict[str, Any]]:
    """Update a user-owned condition by ID. Returns None if not found or owned by another user."""
    parsed_id = parse_uuid(condition_id)
    if parsed_id is None:
        raise ValueError("Invalid condition ID")
    scoped_user_id = _scope_user_id(user_id)

    with get_db_session() as session:
        row = (
            session.query(UserCondition)
            .filter(
                and_(
                    UserCondition.id == parsed_id,
                    UserCondition.user_id == scoped_user_id,
                )
            )
            .first()
        )
        if row is None:
            return None
        if status is not None:
            norm_status = status.strip().lower()
            if norm_status not in ("active", "resolved"):
                raise ValueError("status must be 'active' or 'resolved'.")
            row.status = norm_status
        if severity is not None:
            row.severity = severity.strip() or None
        if notes is not None:
            row.notes = notes.strip() or None
        row.updated_at = utcnow()
        session.flush()
        return row.to_dict()


def delete_user_condition(condition_id: str, user_id: str = "default_user") -> bool:
    """Delete a user-owned condition by ID."""
    parsed_id = parse_uuid(condition_id)
    if parsed_id is None:
        return False
    scoped_user_id = _scope_user_id(user_id)
    with get_db_session() as session:
        row = (
            session.query(UserCondition)
            .filter(
                and_(
                    UserCondition.id == parsed_id,
                    UserCondition.user_id == scoped_user_id,
                )
            )
            .first()
        )
        if row is None:
            return False
        session.delete(row)
        return True


def get_active_condition_constraints(user_id: str = "default_user") -> dict[str, Any]:
    """Aggregate deterministic nutrition, fitness, AQI, and high-risk clinical flags across active conditions."""
    active_conditions = list_user_conditions(user_id=user_id, status="active")
    nutrition_flags: list[str] = []
    fitness_flags: list[str] = []
    aqi_sensitivity = "normal"
    high_risk_clinical = False
    high_risk_conditions: list[str] = []
    names: list[str] = []

    for cond in active_conditions:
        names.append(cond["canonical_name"])
        tags = cond.get("constraint_tags") or {}
        if isinstance(tags, dict):
            for flag in tags.get("nutrition_flags") or []:
                if flag not in nutrition_flags:
                    nutrition_flags.append(flag)
            for flag in tags.get("fitness_flags") or []:
                if flag not in fitness_flags:
                    fitness_flags.append(flag)
            if tags.get("aqi_sensitivity") == "high":
                aqi_sensitivity = "high"
            if tags.get("high_risk_clinical"):
                high_risk_clinical = True
                high_risk_conditions.append(cond["canonical_name"])

    return {
        "active_conditions": active_conditions,
        "condition_names": names,
        "nutrition_flags": nutrition_flags,
        "fitness_flags": fitness_flags,
        "aqi_sensitivity": aqi_sensitivity,
        "high_risk_clinical": high_risk_clinical,
        "high_risk_conditions": high_risk_conditions,
    }


def create_health_metric(
    *,
    user_id: str = "default_user",
    metric_type: str,
    value: float,
    unit: Optional[str] = None,
    measurement_type: str = "point",
    sleep_start: Optional[datetime | str] = None,
    sleep_end: Optional[datetime | str] = None,
    wake_date: Optional[date | str] = None,
    notes: Optional[str] = None,
    source: str = "chat",
    logged_at: Optional[datetime | str] = None,
    tz_name: Optional[str] = None,
) -> dict[str, Any]:
    """Create a normalized, user-scoped HealthMetric."""
    scoped_user_id = _scope_user_id(user_id)
    clean_type = (metric_type or "").strip().lower()
    if not clean_type:
        raise ValueError("metric_type is required.")

    norm_meas = (measurement_type or "point").strip().lower()
    if norm_meas not in ALLOWED_METRIC_MEASUREMENT_TYPES:
        raise ValueError("measurement_type must be 'point', 'cumulative', or 'incremental'.")

    norm_val, norm_unit = normalize_metric_unit(clean_type, value, unit)
    resolved_logged_at = parse_logged_at(logged_at, tz_name=tz_name, user_id=scoped_user_id)

    parsed_sleep_start = (
        parse_logged_at(sleep_start, tz_name=tz_name, user_id=scoped_user_id)
        if sleep_start
        else None
    )
    parsed_sleep_end = (
        parse_logged_at(sleep_end, tz_name=tz_name, user_id=scoped_user_id)
        if sleep_end
        else None
    )
    parsed_wake_date: Optional[date] = None
    if isinstance(wake_date, date) and not isinstance(wake_date, datetime):
        parsed_wake_date = wake_date
    elif isinstance(wake_date, str) and wake_date.strip():
        parsed_wake_date = parse_due_date(wake_date.strip())
    elif clean_type == "sleep_hours":
        tz, _ = resolve_timezone(tz_name=tz_name, user_id=scoped_user_id)
        anchor = parsed_sleep_end or resolved_logged_at
        parsed_wake_date = _utc_naive_to_local_date(anchor, tz)

    with get_db_session() as session:
        _ensure_user_exists(session, scoped_user_id)
        metric = HealthMetric(
            user_id=scoped_user_id,
            metric_type=clean_type,
            value=norm_val,
            unit=norm_unit,
            measurement_type=norm_meas,
            sleep_start=parsed_sleep_start,
            sleep_end=parsed_sleep_end,
            wake_date=parsed_wake_date,
            notes=notes.strip() if isinstance(notes, str) and notes.strip() else None,
            source=(source or "chat").strip(),
            logged_at=resolved_logged_at,
        )
        session.add(metric)
        session.flush()
        return metric.to_dict()


def list_health_metrics(
    *,
    user_id: str = "default_user",
    metric_type: Optional[str] = None,
    days: Optional[int] = 30,
    limit: int = 200,
) -> list[dict[str, Any]]:
    """List user-scoped health metrics ordered most-recent first."""
    scoped_user_id = _scope_user_id(user_id)
    with get_db_session() as session:
        q = session.query(HealthMetric).filter(HealthMetric.user_id == scoped_user_id)
        if metric_type and metric_type.strip():
            q = q.filter(HealthMetric.metric_type == metric_type.strip().lower())
        if days is not None and int(days) > 0:
            cutoff = utcnow() - timedelta(days=int(days))
            q = q.filter(HealthMetric.logged_at >= cutoff)
        rows = (
            q.order_by(HealthMetric.logged_at.desc())
            .limit(max(1, min(500, int(limit))))
            .all()
        )
        return [r.to_dict() for r in rows]


def _aggregate_day_steps(rows: list[HealthMetric]) -> float:
    """Aggregate daily steps: max(cumulative) + sum(incremental) (defaulting point to incremental)."""
    cum_vals = [r.value for r in rows if r.measurement_type == "cumulative"]
    inc_vals = [r.value for r in rows if r.measurement_type != "cumulative"]
    total = (max(cum_vals) if cum_vals else 0.0) + sum(inc_vals)
    return round(total, 1)


def get_health_metrics_summary(
    *,
    user_id: str = "default_user",
    metric_type: Optional[str] = None,
    days: int = 30,
    target_date: Optional[date | str] = None,
    tz_name: Optional[str] = None,
) -> dict[str, Any]:
    """Return Level 2 aggregated health metrics respecting per-metric semantics."""
    scoped_user_id = _scope_user_id(user_id)
    tz, resolved_tz = resolve_timezone(tz_name=tz_name, user_id=scoped_user_id)
    _, _, local_date, _ = get_local_day_bounds(
        tz_name=resolved_tz,
        target_date=target_date,
        user_id=scoped_user_id,
    )
    cutoff = utcnow() - timedelta(days=max(1, int(days)) + 1)

    with get_db_session() as session:
        q = session.query(HealthMetric).filter(
            and_(
                HealthMetric.user_id == scoped_user_id,
                HealthMetric.logged_at >= cutoff,
            )
        )
        if metric_type and metric_type.strip():
            q = q.filter(HealthMetric.metric_type == metric_type.strip().lower())
        rows = q.order_by(HealthMetric.logged_at.asc()).all()

        by_type: dict[str, list[HealthMetric]] = {}
        for r in rows:
            by_type.setdefault(r.metric_type, []).append(r)

        summary: dict[str, Any] = {}
        for mtype, mrows in by_type.items():
            mode = METRIC_AGGREGATION_MODE.get(mtype, "latest")
            unit = mrows[-1].unit
            if mode == "latest":
                latest_row = mrows[-1]
                summary[mtype] = {
                    "aggregation": "latest",
                    "value": latest_row.value,
                    "unit": unit,
                    "logged_at": latest_row.logged_at.isoformat(),
                    "count": len(mrows),
                }
            elif mode == "sum":
                today_rows = [r for r in mrows if _utc_naive_to_local_date(r.logged_at, tz) == local_date]
                summary[mtype] = {
                    "aggregation": "daily_sum",
                    "today_value": round(sum(r.value for r in today_rows), 2),
                    "unit": unit,
                    "date": local_date.isoformat(),
                    "count_today": len(today_rows),
                }
            elif mode == "sum_wake_date":
                today_rows = [
                    r
                    for r in mrows
                    if (r.wake_date or _utc_naive_to_local_date(r.logged_at, tz)) == local_date
                ]
                summary[mtype] = {
                    "aggregation": "wake_date_sum",
                    "today_value": round(sum(r.value for r in today_rows), 2),
                    "unit": unit,
                    "wake_date": local_date.isoformat(),
                    "count_today": len(today_rows),
                }
            elif mode == "steps_hybrid":
                today_rows = [r for r in mrows if _utc_naive_to_local_date(r.logged_at, tz) == local_date]
                summary[mtype] = {
                    "aggregation": "cumulative_max_plus_incremental",
                    "today_value": _aggregate_day_steps(today_rows),
                    "unit": unit,
                    "date": local_date.isoformat(),
                    "count_today": len(today_rows),
                }

        recent_dicts = [r.to_dict() for r in sorted(rows, key=lambda x: x.logged_at, reverse=True)[:25]]

    return {
        "date": local_date.isoformat(),
        "timezone": resolved_tz,
        "metrics": summary,
        "recent": recent_dicts,
    }


def get_health_metric_trend(
    *,
    user_id: str = "default_user",
    metric_type: str = "weight",
    days: int = 30,
    tz_name: Optional[str] = None,
) -> dict[str, Any]:
    """Return daily time-series trend for a metric respecting aggregation semantics."""
    scoped_user_id = _scope_user_id(user_id)
    clean_type = (metric_type or "weight").strip().lower()
    tz, resolved_tz = resolve_timezone(tz_name=tz_name, user_id=scoped_user_id)
    cutoff = utcnow() - timedelta(days=max(1, int(days)))

    with get_db_session() as session:
        rows = (
            session.query(HealthMetric)
            .filter(
                and_(
                    HealthMetric.user_id == scoped_user_id,
                    HealthMetric.metric_type == clean_type,
                    HealthMetric.logged_at >= cutoff,
                )
            )
            .order_by(HealthMetric.logged_at.asc())
            .all()
        )

        by_day: dict[str, list[HealthMetric]] = {}
        for r in rows:
            day_key = (
                r.wake_date.isoformat()
                if clean_type == "sleep_hours" and r.wake_date is not None
                else _utc_naive_to_local_date(r.logged_at, tz).isoformat()
            )
            by_day.setdefault(day_key, []).append(r)

        mode = METRIC_AGGREGATION_MODE.get(clean_type, "latest")
        points: list[dict[str, Any]] = []
        for day_str in sorted(by_day.keys()):
            day_rows = by_day[day_str]
            if mode == "latest":
                val = day_rows[-1].value
            elif mode in ("sum", "sum_wake_date"):
                val = round(sum(r.value for r in day_rows), 2)
            elif mode == "steps_hybrid":
                val = _aggregate_day_steps(day_rows)
            else:
                val = day_rows[-1].value
            points.append({"date": day_str, "value": val, "unit": day_rows[-1].unit})

    return {
        "metric_type": clean_type,
        "timezone": resolved_tz,
        "days": int(days),
        "points": points,
    }


def get_latest_weight_kg(user_id: str = "default_user") -> Optional[float]:
    """Return user's latest recorded weight in kg, or None if unrecorded."""
    scoped_user_id = _scope_user_id(user_id)
    with get_db_session() as session:
        row = (
            session.query(HealthMetric)
            .filter(
                and_(
                    HealthMetric.user_id == scoped_user_id,
                    HealthMetric.metric_type == "weight",
                )
            )
            .order_by(HealthMetric.logged_at.desc())
            .first()
        )
        return float(row.value) if row is not None else None


def update_health_metric(
    metric_id: str,
    *,
    user_id: str = "default_user",
    value: Optional[float] = None,
    unit: Optional[str] = None,
    notes: Optional[str] = None,
    logged_at: Optional[datetime | str] = None,
    tz_name: Optional[str] = None,
) -> Optional[dict[str, Any]]:
    """Update a user-owned HealthMetric by ID."""
    parsed_id = parse_uuid(metric_id)
    if parsed_id is None:
        raise ValueError("Invalid metric ID")
    scoped_user_id = _scope_user_id(user_id)

    with get_db_session() as session:
        row = (
            session.query(HealthMetric)
            .filter(and_(HealthMetric.id == parsed_id, HealthMetric.user_id == scoped_user_id))
            .first()
        )
        if row is None:
            return None
        if value is not None:
            norm_val, norm_unit = normalize_metric_unit(row.metric_type, value, unit or row.unit)
            row.value = norm_val
            row.unit = norm_unit
        if notes is not None:
            row.notes = notes.strip() or None
        if logged_at is not None:
            row.logged_at = parse_logged_at(logged_at, tz_name=tz_name, user_id=scoped_user_id)
        session.flush()
        return row.to_dict()


def delete_health_metric(metric_id: str, user_id: str = "default_user") -> bool:
    """Delete a user-owned HealthMetric by ID."""
    parsed_id = parse_uuid(metric_id)
    if parsed_id is None:
        return False
    scoped_user_id = _scope_user_id(user_id)
    with get_db_session() as session:
        row = (
            session.query(HealthMetric)
            .filter(and_(HealthMetric.id == parsed_id, HealthMetric.user_id == scoped_user_id))
            .first()
        )
        if row is None:
            return False
        session.delete(row)
        return True


def create_workout_session(
    *,
    user_id: str = "default_user",
    activity_type: str,
    duration_minutes: int,
    calories_burned: Optional[int] = None,
    estimated_with_default_weight: bool = False,
    avg_heart_rate: Optional[int] = None,
    max_heart_rate: Optional[int] = None,
    distance_km: Optional[float] = None,
    distance_unit: str = "km",
    notes: Optional[str] = None,
    source: str = "chat",
    logged_at: Optional[datetime | str] = None,
    tz_name: Optional[str] = None,
) -> dict[str, Any]:
    """Create a user-scoped WorkoutSession."""
    scoped_user_id = _scope_user_id(user_id)
    clean_activity = (activity_type or "").strip().lower()
    if not clean_activity:
        raise ValueError("activity_type is required.")
    dur = max(1, int(duration_minutes))
    norm_dist = normalize_distance_to_km(distance_km, distance_unit) if distance_km is not None else None
    resolved_logged_at = parse_logged_at(logged_at, tz_name=tz_name, user_id=scoped_user_id)
    ended_at = resolved_logged_at + timedelta(minutes=dur)

    with get_db_session() as session:
        _ensure_user_exists(session, scoped_user_id)
        row = WorkoutSession(
            user_id=scoped_user_id,
            activity_type=clean_activity,
            duration_minutes=dur,
            calories_burned=int(calories_burned) if calories_burned is not None else None,
            estimated_with_default_weight=bool(estimated_with_default_weight),
            avg_heart_rate=int(avg_heart_rate) if avg_heart_rate is not None else None,
            max_heart_rate=int(max_heart_rate) if max_heart_rate is not None else None,
            distance_km=norm_dist,
            notes=notes.strip() if isinstance(notes, str) and notes.strip() else None,
            source=(source or "chat").strip(),
            logged_at=resolved_logged_at,
            ended_at=ended_at,
        )
        session.add(row)
        session.flush()
        return row.to_dict()


def list_workout_sessions(
    *,
    user_id: str = "default_user",
    days: Optional[int] = 30,
    limit: int = 200,
) -> list[dict[str, Any]]:
    """List user-scoped WorkoutSession rows newest first."""
    scoped_user_id = _scope_user_id(user_id)
    with get_db_session() as session:
        q = session.query(WorkoutSession).filter(WorkoutSession.user_id == scoped_user_id)
        if days is not None and int(days) > 0:
            cutoff = utcnow() - timedelta(days=int(days))
            q = q.filter(WorkoutSession.logged_at >= cutoff)
        rows = (
            q.order_by(WorkoutSession.logged_at.desc())
            .limit(max(1, min(500, int(limit))))
            .all()
        )
        return [r.to_dict() for r in rows]


def get_workout_summary(
    *,
    user_id: str = "default_user",
    days: int = 7,
    tz_name: Optional[str] = None,
) -> dict[str, Any]:
    """Return Level 2 workout stats, daily series/heatmap buckets, and weekly target progress."""
    scoped_user_id = _scope_user_id(user_id)
    tz, resolved_tz = resolve_timezone(tz_name=tz_name, user_id=scoped_user_id)
    _, _, today_local, _ = get_local_day_bounds(tz_name=resolved_tz, user_id=scoped_user_id)
    window_days = max(1, int(days))
    start_date_local = today_local - timedelta(days=window_days - 1)
    cutoff_utc, _, _, _ = get_local_day_bounds(
        tz_name=resolved_tz,
        target_date=start_date_local,
        user_id=scoped_user_id,
    )

    with get_db_session() as session:
        rows = (
            session.query(WorkoutSession)
            .filter(
                and_(
                    WorkoutSession.user_id == scoped_user_id,
                    WorkoutSession.logged_at >= cutoff_utc,
                )
            )
            .order_by(WorkoutSession.logged_at.desc())
            .all()
        )
        profile = (
            session.query(UserHealthProfile)
            .filter(UserHealthProfile.user_id == scoped_user_id)
            .first()
        )

        daily: dict[str, dict[str, Any]] = {}
        total_duration = 0
        total_calories = 0
        active_days: set[str] = set()
        today_calories = 0
        today_minutes = 0

        for w in rows:
            d_str = _utc_naive_to_local_date(w.logged_at, tz).isoformat()
            active_days.add(d_str)
            dur = int(w.duration_minutes or 0)
            cals = int(w.calories_burned or 0)
            total_duration += dur
            total_calories += cals
            if d_str == today_local.isoformat():
                today_calories += cals
                today_minutes += dur
            bucket = daily.setdefault(
                d_str,
                {"date": d_str, "sessions": 0, "duration_minutes": 0, "calories_burned": 0},
            )
            bucket["sessions"] += 1
            bucket["duration_minutes"] += dur
            bucket["calories_burned"] += cals

        weekly_target_days = profile.weekly_workout_days if profile else None
        session_dicts = [w.to_dict() for w in rows]

    return {
        "days": window_days,
        "timezone": resolved_tz,
        "session_count": len(session_dicts),
        "active_days": len(active_days),
        "weekly_workout_days_target": weekly_target_days,
        "total_duration_minutes": total_duration,
        "total_calories_burned": total_calories,
        "today_duration_minutes": today_minutes,
        "today_calories_burned": today_calories,
        "daily_breakdown": [daily[k] for k in sorted(daily.keys())],
        "sessions": session_dicts,
    }


def update_workout_session(
    workout_id: str,
    *,
    user_id: str = "default_user",
    activity_type: Optional[str] = None,
    duration_minutes: Optional[int] = None,
    calories_burned: Optional[int] = None,
    distance_km: Optional[float] = None,
    avg_heart_rate: Optional[int] = None,
    notes: Optional[str] = None,
    logged_at: Optional[datetime | str] = None,
    tz_name: Optional[str] = None,
) -> Optional[dict[str, Any]]:
    """Update a user-owned WorkoutSession by ID."""
    parsed_id = parse_uuid(workout_id)
    if parsed_id is None:
        raise ValueError("Invalid workout ID")
    scoped_user_id = _scope_user_id(user_id)

    with get_db_session() as session:
        row = (
            session.query(WorkoutSession)
            .filter(and_(WorkoutSession.id == parsed_id, WorkoutSession.user_id == scoped_user_id))
            .first()
        )
        if row is None:
            return None
        if activity_type is not None and activity_type.strip():
            row.activity_type = activity_type.strip().lower()
        if duration_minutes is not None:
            row.duration_minutes = max(1, int(duration_minutes))
        if calories_burned is not None:
            row.calories_burned = max(0, int(calories_burned))
        if distance_km is not None:
            row.distance_km = round(float(distance_km), 3)
        if avg_heart_rate is not None:
            row.avg_heart_rate = int(avg_heart_rate)
        if notes is not None:
            row.notes = notes.strip() or None
        if logged_at is not None:
            row.logged_at = parse_logged_at(logged_at, tz_name=tz_name, user_id=scoped_user_id)
        row.ended_at = row.logged_at + timedelta(minutes=row.duration_minutes)
        session.flush()
        return row.to_dict()


def delete_workout_session(workout_id: str, user_id: str = "default_user") -> bool:
    """Delete a user-owned WorkoutSession by ID."""
    parsed_id = parse_uuid(workout_id)
    if parsed_id is None:
        return False
    scoped_user_id = _scope_user_id(user_id)
    with get_db_session() as session:
        row = (
            session.query(WorkoutSession)
            .filter(and_(WorkoutSession.id == parsed_id, WorkoutSession.user_id == scoped_user_id))
            .first()
        )
        if row is None:
            return False
        session.delete(row)
        return True


def save_diet_plan(
    *,
    user_id: str = "default_user",
    name: str,
    goal: Optional[str] = None,
    target_calories: Optional[int] = None,
    target_protein_g: Optional[int] = None,
    target_carbs_g: Optional[int] = None,
    target_fat_g: Optional[int] = None,
    meals: list[dict[str, Any]],
    tz_name: Optional[str] = None,
) -> dict[str, Any]:
    """Save a new active DietPlan, atomically deactivating any prior active plans for that user."""
    scoped_user_id = _scope_user_id(user_id)
    clean_name = (name or "").strip()
    if not clean_name:
        raise ValueError("Diet plan name cannot be empty.")
    if not isinstance(meals, list) or not meals:
        raise ValueError("Diet plan must include at least one meal.")

    _, _, today_local, _ = get_local_day_bounds(tz_name=tz_name, user_id=scoped_user_id)
    with get_db_session() as session:
        _ensure_user_exists(session, scoped_user_id)
        prior_active = (
            session.query(DietPlan)
            .filter(and_(DietPlan.user_id == scoped_user_id, DietPlan.is_active.is_(True)))
            .all()
        )
        for p in prior_active:
            p.is_active = False
            p.active_until = today_local
            p.updated_at = utcnow()

        plan = DietPlan(
            user_id=scoped_user_id,
            name=clean_name,
            goal=goal.strip().lower() if isinstance(goal, str) and goal.strip() else None,
            target_calories=int(target_calories) if target_calories is not None else None,
            target_protein_g=int(target_protein_g) if target_protein_g is not None else None,
            target_carbs_g=int(target_carbs_g) if target_carbs_g is not None else None,
            target_fat_g=int(target_fat_g) if target_fat_g is not None else None,
            meals_json=json.dumps(meals),
            is_active=True,
            active_from=today_local,
        )
        session.add(plan)
        session.flush()
        return plan.to_dict()


def get_active_diet_plan(user_id: str = "default_user") -> Optional[dict[str, Any]]:
    """Return the currently active DietPlan for `user_id`, if any."""
    scoped_user_id = _scope_user_id(user_id)
    with get_db_session() as session:
        plan = (
            session.query(DietPlan)
            .filter(and_(DietPlan.user_id == scoped_user_id, DietPlan.is_active.is_(True)))
            .order_by(DietPlan.created_at.desc())
            .first()
        )
        return plan.to_dict() if plan else None


def list_diet_plans(user_id: str = "default_user", limit: int = 20) -> list[dict[str, Any]]:
    """List user-scoped DietPlans."""
    scoped_user_id = _scope_user_id(user_id)
    with get_db_session() as session:
        rows = (
            session.query(DietPlan)
            .filter(DietPlan.user_id == scoped_user_id)
            .order_by(DietPlan.is_active.desc(), DietPlan.created_at.desc())
            .limit(max(1, min(100, int(limit))))
            .all()
        )
        return [r.to_dict() for r in rows]


def update_diet_plan(
    plan_id: str,
    *,
    user_id: str = "default_user",
    name: Optional[str] = None,
    target_calories: Optional[int] = None,
    target_protein_g: Optional[int] = None,
    target_carbs_g: Optional[int] = None,
    target_fat_g: Optional[int] = None,
    meals: Optional[list[dict[str, Any]]] = None,
    is_active: Optional[bool] = None,
) -> Optional[dict[str, Any]]:
    """Update a user-owned DietPlan by ID."""
    parsed_id = parse_uuid(plan_id)
    if parsed_id is None:
        raise ValueError("Invalid diet plan ID")
    scoped_user_id = _scope_user_id(user_id)

    with get_db_session() as session:
        plan = (
            session.query(DietPlan)
            .filter(and_(DietPlan.id == parsed_id, DietPlan.user_id == scoped_user_id))
            .first()
        )
        if plan is None:
            return None
        if name is not None and name.strip():
            plan.name = name.strip()
        if target_calories is not None:
            plan.target_calories = int(target_calories)
        if target_protein_g is not None:
            plan.target_protein_g = int(target_protein_g)
        if target_carbs_g is not None:
            plan.target_carbs_g = int(target_carbs_g)
        if target_fat_g is not None:
            plan.target_fat_g = int(target_fat_g)
        if meals is not None:
            plan.meals_json = json.dumps(meals)
        if is_active is not None:
            plan.is_active = bool(is_active)
            if not is_active and plan.active_until is None:
                plan.active_until = utcnow().date()
        plan.updated_at = utcnow()
        session.flush()
        return plan.to_dict()


def delete_diet_plan(plan_id: str, user_id: str = "default_user") -> bool:
    """Delete a user-owned DietPlan by ID."""
    parsed_id = parse_uuid(plan_id)
    if parsed_id is None:
        return False
    scoped_user_id = _scope_user_id(user_id)
    with get_db_session() as session:
        plan = (
            session.query(DietPlan)
            .filter(and_(DietPlan.id == parsed_id, DietPlan.user_id == scoped_user_id))
            .first()
        )
        if plan is None:
            return False
        session.delete(plan)
        return True


def create_meal_calculation_draft(
    *,
    user_id: str = "default_user",
    payload: dict[str, Any],
    ttl_minutes: int = 30,
) -> str:
    """Persist an expiring user-scoped meal calculation draft and return its calculation_id."""
    scoped_user_id = _scope_user_id(user_id)
    calc_id = f"calc_{uuid.uuid4().hex[:16]}"
    now = utcnow()
    expires_at = now + timedelta(minutes=max(1, int(ttl_minutes)))
    with get_db_session() as session:
        _ensure_user_exists(session, scoped_user_id)
        # Prune expired drafts for this user opportunistically
        session.query(MealCalculationDraft).filter(
            and_(
                MealCalculationDraft.user_id == scoped_user_id,
                MealCalculationDraft.expires_at < now,
            )
        ).delete(synchronize_session=False)
        session.add(
            MealCalculationDraft(
                id=calc_id,
                user_id=scoped_user_id,
                payload_json=json.dumps(payload),
                expires_at=expires_at,
                created_at=now,
            )
        )
    return calc_id


def get_meal_calculation_draft(
    calculation_id: str,
    *,
    user_id: str = "default_user",
) -> Optional[dict[str, Any]]:
    """Retrieve a non-expired, user-owned meal calculation draft."""
    scoped_user_id = _scope_user_id(user_id)
    clean_id = (calculation_id or "").strip()
    if not clean_id:
        return None
    now = utcnow()
    with get_db_session() as session:
        draft = (
            session.query(MealCalculationDraft)
            .filter(
                and_(
                    MealCalculationDraft.id == clean_id,
                    MealCalculationDraft.user_id == scoped_user_id,
                )
            )
            .first()
        )
        if draft is None or draft.expires_at < now:
            return None
        return {
            "id": draft.id,
            "user_id": draft.user_id,
            "payload": _safe_json_loads(draft.payload_json, {}),
            "logged_meal_id": str(draft.logged_meal_id) if draft.logged_meal_id else None,
            "expires_at": draft.expires_at.isoformat(),
        }


def create_meal_log(
    *,
    user_id: str = "default_user",
    meal_name: str,
    meal_type: str = "snack",
    ingredients: Optional[list[str]] = None,
    calories: int = 0,
    protein_g: float = 0.0,
    carbs_g: float = 0.0,
    fat_g: float = 0.0,
    fiber_g: float = 0.0,
    allergen_warning: Optional[list[dict[str, str]]] = None,
    calculation_id: Optional[str] = None,
    source: str = "chat",
    logged_at: Optional[datetime | str] = None,
    tz_name: Optional[str] = None,
) -> tuple[dict[str, Any], bool]:
    """
    Persist a user-scoped MealLog. If `calculation_id` was already logged by this user,
    return `(existing_meal_dict, True)` idempotently without creating a duplicate.
    """
    scoped_user_id = _scope_user_id(user_id)
    clean_name = (meal_name or "").strip() or "Logged Meal"
    clean_type = (meal_type or "snack").strip().lower()
    resolved_logged_at = parse_logged_at(logged_at, tz_name=tz_name, user_id=scoped_user_id)
    clean_calc_id = calculation_id.strip() if isinstance(calculation_id, str) and calculation_id.strip() else None

    with get_db_session() as session:
        _ensure_user_exists(session, scoped_user_id)

        if clean_calc_id:
            existing_by_calc = (
                session.query(MealLog)
                .filter(
                    and_(
                        MealLog.user_id == scoped_user_id,
                        MealLog.calculation_id == clean_calc_id,
                    )
                )
                .first()
            )
            if existing_by_calc is not None:
                return existing_by_calc.to_dict(), True

            draft = (
                session.query(MealCalculationDraft)
                .filter(
                    and_(
                        MealCalculationDraft.id == clean_calc_id,
                        MealCalculationDraft.user_id == scoped_user_id,
                    )
                )
                .first()
            )
            if draft is not None and draft.logged_meal_id is not None:
                existing_meal = (
                    session.query(MealLog)
                    .filter(
                        and_(
                            MealLog.id == draft.logged_meal_id,
                            MealLog.user_id == scoped_user_id,
                        )
                    )
                    .first()
                )
                if existing_meal is not None:
                    return existing_meal.to_dict(), True

        meal = MealLog(
            user_id=scoped_user_id,
            meal_name=clean_name,
            meal_type=clean_type,
            ingredients_json=json.dumps(list(ingredients or [])),
            calories=max(0, int(round(calories))),
            protein_g=round(max(0.0, float(protein_g)), 1),
            carbs_g=round(max(0.0, float(carbs_g)), 1),
            fat_g=round(max(0.0, float(fat_g)), 1),
            fiber_g=round(max(0.0, float(fiber_g)), 1),
            allergen_warning=json.dumps(allergen_warning) if allergen_warning else None,
            calculation_id=clean_calc_id,
            source=(source or "chat").strip(),
            logged_at=resolved_logged_at,
        )
        try:
            with session.begin_nested():
                session.add(meal)
                session.flush()
        except IntegrityError:
            if clean_calc_id:
                existing_by_calc = (
                    session.query(MealLog)
                    .filter(
                        and_(
                            MealLog.user_id == scoped_user_id,
                            MealLog.calculation_id == clean_calc_id,
                        )
                    )
                    .first()
                )
                if existing_by_calc is not None:
                    return existing_by_calc.to_dict(), True
            raise

        if clean_calc_id:
            draft = (
                session.query(MealCalculationDraft)
                .filter(
                    and_(
                        MealCalculationDraft.id == clean_calc_id,
                        MealCalculationDraft.user_id == scoped_user_id,
                    )
                )
                .first()
            )
            if draft is not None:
                draft.logged_meal_id = meal.id
                session.flush()

        return meal.to_dict(), False


def list_meal_logs(
    *,
    user_id: str = "default_user",
    target_date: Optional[date | str] = None,
    days: Optional[int] = None,
    limit: int = 200,
    tz_name: Optional[str] = None,
) -> list[dict[str, Any]]:
    """List user-scoped MealLogs filtered by local calendar date or trailing days."""
    scoped_user_id = _scope_user_id(user_id)
    with get_db_session() as session:
        q = session.query(MealLog).filter(MealLog.user_id == scoped_user_id)
        if target_date is not None:
            start_utc, end_utc, _, _ = get_local_day_bounds(
                tz_name=tz_name,
                target_date=target_date,
                user_id=scoped_user_id,
            )
            q = q.filter(and_(MealLog.logged_at >= start_utc, MealLog.logged_at < end_utc))
        elif days is not None and int(days) > 0:
            cutoff = utcnow() - timedelta(days=int(days))
            q = q.filter(MealLog.logged_at >= cutoff)
        rows = (
            q.order_by(MealLog.logged_at.desc())
            .limit(max(1, min(500, int(limit))))
            .all()
        )
        return [r.to_dict() for r in rows]


def get_nutrition_summary(
    *,
    user_id: str = "default_user",
    target_date: Optional[date | str] = None,
    tz_name: Optional[str] = None,
) -> dict[str, Any]:
    """Return Level 2 local-day macro totals vs active DietPlan targets."""
    scoped_user_id = _scope_user_id(user_id)
    start_utc, end_utc, local_date, resolved_tz = get_local_day_bounds(
        tz_name=tz_name,
        target_date=target_date,
        user_id=scoped_user_id,
    )

    with get_db_session() as session:
        meals = (
            session.query(MealLog)
            .filter(
                and_(
                    MealLog.user_id == scoped_user_id,
                    MealLog.logged_at >= start_utc,
                    MealLog.logged_at < end_utc,
                )
            )
            .order_by(MealLog.logged_at.asc())
            .all()
        )
        active_plan = (
            session.query(DietPlan)
            .filter(and_(DietPlan.user_id == scoped_user_id, DietPlan.is_active.is_(True)))
            .order_by(DietPlan.created_at.desc())
            .first()
        )

        totals = {
            "calories": sum(int(m.calories or 0) for m in meals),
            "protein_g": round(sum(float(m.protein_g or 0.0) for m in meals), 1),
            "carbs_g": round(sum(float(m.carbs_g or 0.0) for m in meals), 1),
            "fat_g": round(sum(float(m.fat_g or 0.0) for m in meals), 1),
            "fiber_g": round(sum(float(m.fiber_g or 0.0) for m in meals), 1),
        }

        targets: Optional[dict[str, Any]] = None
        remaining: Optional[dict[str, Any]] = None
        if active_plan is not None:
            targets = {
                "plan_id": str(active_plan.id),
                "plan_name": active_plan.name,
                "calories": active_plan.target_calories,
                "protein_g": active_plan.target_protein_g,
                "carbs_g": active_plan.target_carbs_g,
                "fat_g": active_plan.target_fat_g,
            }
            remaining = {
                "calories": (
                    active_plan.target_calories - totals["calories"]
                    if active_plan.target_calories is not None
                    else None
                ),
                "protein_g": (
                    round(active_plan.target_protein_g - totals["protein_g"], 1)
                    if active_plan.target_protein_g is not None
                    else None
                ),
                "carbs_g": (
                    round(active_plan.target_carbs_g - totals["carbs_g"], 1)
                    if active_plan.target_carbs_g is not None
                    else None
                ),
                "fat_g": (
                    round(active_plan.target_fat_g - totals["fat_g"], 1)
                    if active_plan.target_fat_g is not None
                    else None
                ),
            }

        meal_dicts = [m.to_dict() for m in meals]

    return {
        "date": local_date.isoformat(),
        "timezone": resolved_tz,
        "meal_count": len(meal_dicts),
        "totals": totals,
        "targets": targets,
        "remaining": remaining,
        "meals": meal_dicts,
    }


def update_meal_log(
    meal_id: str,
    *,
    user_id: str = "default_user",
    meal_name: Optional[str] = None,
    meal_type: Optional[str] = None,
    calories: Optional[int] = None,
    protein_g: Optional[float] = None,
    carbs_g: Optional[float] = None,
    fat_g: Optional[float] = None,
    fiber_g: Optional[float] = None,
    ingredients: Optional[list[str]] = None,
    logged_at: Optional[datetime | str] = None,
    tz_name: Optional[str] = None,
) -> Optional[dict[str, Any]]:
    """Update a user-owned MealLog by ID."""
    parsed_id = parse_uuid(meal_id)
    if parsed_id is None:
        raise ValueError("Invalid meal ID")
    scoped_user_id = _scope_user_id(user_id)

    with get_db_session() as session:
        row = (
            session.query(MealLog)
            .filter(and_(MealLog.id == parsed_id, MealLog.user_id == scoped_user_id))
            .first()
        )
        if row is None:
            return None
        if meal_name is not None and meal_name.strip():
            row.meal_name = meal_name.strip()
        if meal_type is not None and meal_type.strip():
            row.meal_type = meal_type.strip().lower()
        if calories is not None:
            row.calories = max(0, int(calories))
        if protein_g is not None:
            row.protein_g = round(max(0.0, float(protein_g)), 1)
        if carbs_g is not None:
            row.carbs_g = round(max(0.0, float(carbs_g)), 1)
        if fat_g is not None:
            row.fat_g = round(max(0.0, float(fat_g)), 1)
        if fiber_g is not None:
            row.fiber_g = round(max(0.0, float(fiber_g)), 1)
        if ingredients is not None:
            row.ingredients_json = json.dumps(list(ingredients))
        if logged_at is not None:
            row.logged_at = parse_logged_at(logged_at, tz_name=tz_name, user_id=scoped_user_id)
        session.flush()
        return row.to_dict()


def delete_meal_log(meal_id: str, user_id: str = "default_user") -> bool:
    """Delete a user-owned MealLog by ID."""
    parsed_id = parse_uuid(meal_id)
    if parsed_id is None:
        return False
    scoped_user_id = _scope_user_id(user_id)
    with get_db_session() as session:
        row = (
            session.query(MealLog)
            .filter(and_(MealLog.id == parsed_id, MealLog.user_id == scoped_user_id))
            .first()
        )
        if row is None:
            return False
        session.delete(row)
        return True


def modify_or_delete_wellness_entry(
    *,
    entry_type: str,
    entry_id: str,
    action: str,
    user_id: str = "default_user",
    updates: Optional[dict[str, Any]] = None,
    tz_name: Optional[str] = None,
) -> dict[str, Any]:
    """Edit or delete a user-owned meal, workout, or health metric entry."""
    norm_type = (entry_type or "").strip().lower()
    norm_action = (action or "").strip().lower()
    scoped_user_id = _scope_user_id(user_id)
    payload = updates or {}

    if norm_action not in ("edit", "update", "delete", "undo"):
        return {"ok": False, "error": "action must be 'edit' or 'delete'."}

    if norm_type in ("meal", "meal_log"):
        if norm_action in ("delete", "undo"):
            ok = delete_meal_log(entry_id, user_id=scoped_user_id)
            return {"ok": ok, "entry_type": "meal", "entry_id": entry_id, "deleted": ok}
        updated = update_meal_log(
            entry_id,
            user_id=scoped_user_id,
            meal_name=payload.get("meal_name"),
            meal_type=payload.get("meal_type"),
            calories=payload.get("calories"),
            protein_g=payload.get("protein_g"),
            carbs_g=payload.get("carbs_g"),
            fat_g=payload.get("fat_g"),
            fiber_g=payload.get("fiber_g"),
            ingredients=payload.get("ingredients"),
            logged_at=payload.get("logged_at"),
            tz_name=tz_name,
        )
        return {"ok": updated is not None, "entry_type": "meal", "entry": updated}

    if norm_type in ("workout", "workout_session"):
        if norm_action in ("delete", "undo"):
            ok = delete_workout_session(entry_id, user_id=scoped_user_id)
            return {"ok": ok, "entry_type": "workout", "entry_id": entry_id, "deleted": ok}
        updated = update_workout_session(
            entry_id,
            user_id=scoped_user_id,
            activity_type=payload.get("activity_type"),
            duration_minutes=payload.get("duration_minutes"),
            calories_burned=payload.get("calories_burned"),
            distance_km=payload.get("distance_km"),
            avg_heart_rate=payload.get("avg_heart_rate"),
            notes=payload.get("notes"),
            logged_at=payload.get("logged_at"),
            tz_name=tz_name,
        )
        return {"ok": updated is not None, "entry_type": "workout", "entry": updated}

    if norm_type in ("metric", "health_metric"):
        if norm_action in ("delete", "undo"):
            ok = delete_health_metric(entry_id, user_id=scoped_user_id)
            return {"ok": ok, "entry_type": "metric", "entry_id": entry_id, "deleted": ok}
        updated = update_health_metric(
            entry_id,
            user_id=scoped_user_id,
            value=payload.get("value"),
            unit=payload.get("unit"),
            notes=payload.get("notes"),
            logged_at=payload.get("logged_at"),
            tz_name=tz_name,
        )
        return {"ok": updated is not None, "entry_type": "metric", "entry": updated}

    return {"ok": False, "error": f"Unsupported entry_type '{entry_type}'."}


def get_readiness_summary(
    *,
    user_id: str = "default_user",
    target_date: Optional[date | str] = None,
    tz_name: Optional[str] = None,
) -> dict[str, Any]:
    """Return Level 2 comprehensive physical readiness summary (sleep, hydration, HR, workouts, nutrition, conditions)."""
    scoped_user_id = _scope_user_id(user_id)
    profile = get_health_profile(user_id=scoped_user_id)
    metrics_summary = get_health_metrics_summary(
        user_id=scoped_user_id,
        days=7,
        target_date=target_date,
        tz_name=tz_name,
    )
    nutrition = get_nutrition_summary(
        user_id=scoped_user_id,
        target_date=target_date,
        tz_name=tz_name,
    )
    workouts = get_workout_summary(
        user_id=scoped_user_id,
        days=7,
        tz_name=tz_name,
    )
    constraints = get_active_condition_constraints(user_id=scoped_user_id)
    region = resolve_user_region(user_id=scoped_user_id, tz_name=tz_name)

    water_target = (profile or {}).get("water_target_ml")
    water_target_note = None
    if water_target is None:
        water_target = 2500
        water_target_note = "general baseline (2500 ml) — not yet personalized in profile"

    return {
        "date": nutrition["date"],
        "timezone": nutrition["timezone"],
        "region": region,
        "profile": profile,
        "metrics": metrics_summary["metrics"],
        "hydration": {
            "today_ml": (metrics_summary["metrics"].get("water_ml") or {}).get("today_value", 0),
            "target_ml": water_target,
            "target_note": water_target_note,
        },
        "sleep": {
            "today_hours": (metrics_summary["metrics"].get("sleep_hours") or {}).get("today_value"),
            "target_hours": (profile or {}).get("sleep_target_hrs"),
            "latest_quality": (metrics_summary["metrics"].get("sleep_quality") or {}).get("value"),
        },
        "nutrition": {
            "totals": nutrition["totals"],
            "targets": nutrition["targets"],
            "remaining": nutrition["remaining"],
            "meal_count": nutrition["meal_count"],
        },
        "workouts": {
            "today_duration_minutes": workouts["today_duration_minutes"],
            "today_calories_burned": workouts["today_calories_burned"],
            "weekly_sessions": workouts["session_count"],
            "weekly_active_days": workouts["active_days"],
            "weekly_workout_days_target": workouts["weekly_workout_days_target"],
            "weekly_duration_minutes": workouts["total_duration_minutes"],
            "weekly_calories_burned": workouts["total_calories_burned"],
        },
        "conditions": constraints,
    }


# ---------------------------------------------------------------------------
# User Personalization Preferences CRUD
# ---------------------------------------------------------------------------
_db_logger = logging.getLogger("amica.database")


def get_user_preferences(user_id: str = "default_user") -> dict[str, Any]:
    """Return user preferences without mutating the database on read."""
    scoped_user_id = _scope_user_id(user_id)
    with get_db_session() as session:
        row = (
            session.query(UserPreference)
            .filter(UserPreference.user_id == scoped_user_id)
            .first()
        )
        if row is None:
            return {
                "user_id": scoped_user_id,
                "vibe": "warm",
                "updated_at": None,
            }
        return row.to_dict()


def upsert_user_preferences(
    user_id: str = "default_user",
    *,
    vibe: Optional[str] = None,
) -> dict[str, Any]:
    """Validate and transactionally create or update UserPreference for `user_id`."""
    scoped_user_id = _scope_user_id(user_id)
    validated_vibe = normalize_vibe(vibe if vibe is not None else "warm")

    last_exc: Optional[Exception] = None
    for attempt in range(3):
        try:
            with get_db_session() as session:
                _ensure_user_exists(session, scoped_user_id)
                row = (
                    session.query(UserPreference)
                    .filter(UserPreference.user_id == scoped_user_id)
                    .first()
                )
                if row is None:
                    row = UserPreference(
                        user_id=scoped_user_id,
                        vibe=validated_vibe,
                        extensions_json="{}",
                    )
                    session.add(row)
                else:
                    row.vibe = validated_vibe
                    row.updated_at = utcnow()
                session.flush()
                return row.to_dict()
        except IntegrityError as exc:
            last_exc = exc
            _db_logger.debug(
                "Retrying upsert_user_preferences after IntegrityError (user_id=%s, attempt=%d)",
                scoped_user_id,
                attempt + 1,
            )
            continue

    assert last_exc is not None
    raise last_exc
