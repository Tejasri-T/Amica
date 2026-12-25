"""
Amica — Email Integration SQLAlchemy Models (Provider-Agnostic)
Three-layer boundary:
1. Connected provider holds original bodies & attachments (NOT mirrored here).
2. These tables hold minimal metadata (NO permanent body or snippet columns!),
   two-level Email Memory (Level A thread + Level B individual knowledge records),
   follow-ups, task proposals, deduplicated notifications, and Phase 4B context.
3. Approved tasks live in existing `tasks` table with `tags_json` & `source_*` refs.
Strictly isolated from `user_memories` (Personal Memory).
"""

from __future__ import annotations

import json
import uuid
from typing import Any

from sqlalchemy import (
    Boolean,
    Column,
    Date,
    DateTime,
    ForeignKey,
    Index,
    Integer,
    String,
    Text,
    UniqueConstraint,
    Uuid,
)

from database import Base, utcnow


def _json_loads(raw: Any, default: Any) -> Any:
    if raw is None or raw == "":
        return default
    if isinstance(raw, (list, dict)):
        return raw
    try:
        return json.loads(raw)
    except Exception:
        return default


# Orthogonal vocabulary constants
ALLOWED_EMAIL_SOURCE_STATUSES = frozenset({"available", "unavailable", "access_revoked", "unknown"})
ALLOWED_RECORD_STATUSES = frozenset({"current", "superseded", "resolved", "dismissed"})
ALLOWED_CERTAINTY_LEVELS = frozenset({"suggested", "requested", "promised", "confirmed", "inferred"})
ALLOWED_RECORD_TYPES = frozenset({"fact", "decision", "commitment", "deadline", "open_question", "change"})
ALLOWED_EMAIL_CATEGORIES = frozenset(
    {
        "important",
        "urgent",
        "action_required",
        "informational",
        "social",
        "promotional",
        "irrelevant",
    }
)
ALLOWED_PROCESSING_STATES = frozenset({"pending", "screened_skipped", "processed", "failed"})
ALLOWED_SCREENING_OUTCOMES = frozenset({"pending", "skipped_noise", "escalated", "duplicate"})
ALLOWED_FOLLOW_UP_DIRECTIONS = frozenset({"waiting_for_user", "waiting_for_other"})
ALLOWED_FOLLOW_UP_STATUSES = frozenset({"open", "resolved", "dismissed"})
ALLOWED_ALERT_THRESHOLDS = frozenset({"urgent_important", "important", "none"})
ALLOWED_PROPOSAL_KINDS = frozenset({"create", "update_deadline", "cancel_or_complete"})
ALLOWED_PENDING_ACTION_STATUSES = frozenset(
    {"pending", "sending", "sent", "cancelled", "expired", "failed", "send_unknown"}
)
ACTIVE_PENDING_ACTION_STATUSES: tuple[str, ...] = ("pending", "sending", "failed", "send_unknown")


class EmailAccount(Base):
    """Connected email account configuration, encrypted tokens, and monitoring state."""

    __tablename__ = "email_accounts"
    __table_args__ = (
        UniqueConstraint("user_id", "provider", "account_email", name="uq_email_account_user_provider_email"),
        Index("ix_email_accounts_user_status", "user_id", "status"),
    )

    id = Column(Uuid(as_uuid=True), primary_key=True, default=uuid.uuid4)
    user_id = Column(
        String(120),
        ForeignKey("users.id", ondelete="CASCADE"),
        nullable=False,
        index=True,
    )
    provider = Column(String(40), nullable=False, default="gmail")
    account_email = Column(String(255), nullable=False)
    display_name = Column(String(255), nullable=True)
    encrypted_tokens = Column(Text, nullable=True)
    scopes_json = Column(Text, nullable=False, default="[]")
    status = Column(String(30), nullable=False, default="connected")
    sync_cursor = Column(String(255), nullable=True)
    last_checked_at = Column(DateTime, nullable=True)
    next_check_at = Column(DateTime, nullable=True)
    last_error = Column(String(350), nullable=True)

    # Monitoring defaults per v2.1 plan: periodic every 180 min, in-app important-only, event-driven off
    monitoring_mode = Column(String(30), nullable=False, default="periodic")
    check_interval_minutes = Column(Integer, nullable=False, default=180)
    monitoring_paused = Column(Boolean, nullable=False, default=False)
    event_driven_enabled = Column(Boolean, nullable=False, default=False)
    in_app_alerts_enabled = Column(Boolean, nullable=False, default=True)
    alert_threshold = Column(String(30), nullable=False, default="urgent_important")
    history_window_days = Column(Integer, nullable=False, default=30)

    created_at = Column(DateTime, default=utcnow)
    updated_at = Column(DateTime, default=utcnow, onupdate=utcnow)

    def to_dict(self) -> dict[str, Any]:
        scopes = _json_loads(self.scopes_json, [])
        has_compose = any("gmail.compose" in s or "gmail.send" in s for s in scopes)
        return {
            "id": str(self.id),
            "user_id": self.user_id,
            "provider": self.provider,
            "account_email": self.account_email,
            "display_name": self.display_name,
            "scopes": scopes,
            "can_send": has_compose,
            "status": self.status,
            "has_cursor": bool(self.sync_cursor),
            "last_checked_at": self.last_checked_at.isoformat() if self.last_checked_at else None,
            "next_check_at": self.next_check_at.isoformat() if self.next_check_at else None,
            "last_error": self.last_error,
            "monitoring_mode": self.monitoring_mode,
            "check_interval_minutes": self.check_interval_minutes,
            "monitoring_paused": bool(self.monitoring_paused),
            "event_driven_enabled": bool(self.event_driven_enabled),
            "in_app_alerts_enabled": bool(self.in_app_alerts_enabled),
            "alert_threshold": self.alert_threshold,
            "history_window_days": self.history_window_days,
            "created_at": self.created_at.isoformat() if self.created_at else None,
            "updated_at": self.updated_at.isoformat() if self.updated_at else None,
        }


class EmailMessageMeta(Base):
    """
    Minimal normalized message metadata & idempotent per-message sync state.
    BY DESIGN: NO email body column and NO permanent preview_snippet column.
    """

    __tablename__ = "email_message_meta"
    __table_args__ = (
        UniqueConstraint("account_id", "external_message_id", name="uq_email_meta_account_msg"),
        Index("ix_email_meta_user_thread", "user_id", "external_thread_id"),
        Index("ix_email_meta_account_state", "account_id", "processing_state"),
        Index("ix_email_meta_user_sent_at", "user_id", "sent_at"),
    )

    id = Column(Uuid(as_uuid=True), primary_key=True, default=uuid.uuid4)
    user_id = Column(String(120), ForeignKey("users.id", ondelete="CASCADE"), nullable=False, index=True)
    account_id = Column(Uuid(as_uuid=True), ForeignKey("email_accounts.id", ondelete="CASCADE"), nullable=False)
    provider = Column(String(40), nullable=False, default="gmail")
    external_message_id = Column(String(255), nullable=False)
    external_thread_id = Column(String(255), nullable=False)
    folder_role = Column(String(30), nullable=False, default="inbox")
    sender = Column(String(320), nullable=False, default="")
    recipients_json = Column(Text, nullable=False, default="[]")
    cc_json = Column(Text, nullable=False, default="[]")
    subject = Column(String(512), nullable=False, default="")
    sent_at = Column(DateTime, nullable=True)
    has_attachments = Column(Boolean, nullable=False, default=False)
    attachment_names_json = Column(Text, nullable=False, default="[]")
    labels_json = Column(Text, nullable=False, default="[]")
    in_reply_to = Column(String(255), nullable=True)
    references_json = Column(Text, nullable=False, default="[]")
    rfc_message_id = Column(String(255), nullable=True)
    is_bulk_or_list = Column(Boolean, nullable=False, default=False)

    # Screening & idempotent processing state
    screening_outcome = Column(String(30), nullable=False, default="pending")
    screening_reason = Column(String(300), nullable=True)
    processing_state = Column(String(30), nullable=False, default="pending")
    processing_attempts = Column(Integer, nullable=False, default=0)
    last_error = Column(String(300), nullable=True)
    source_status = Column(String(30), nullable=False, default="available")

    # Derived classification (no raw body stored)
    categories_json = Column(Text, nullable=False, default="[]")
    intent = Column(String(80), nullable=True)
    response_needed = Column(Boolean, nullable=False, default=False)
    urgency_level = Column(String(30), nullable=False, default="none")

    created_at = Column(DateTime, default=utcnow)
    updated_at = Column(DateTime, default=utcnow, onupdate=utcnow)

    def to_dict(self) -> dict[str, Any]:
        return {
            "id": str(self.id),
            "user_id": self.user_id,
            "account_id": str(self.account_id),
            "provider": self.provider,
            "external_message_id": self.external_message_id,
            "external_thread_id": self.external_thread_id,
            "folder_role": self.folder_role,
            "sender": self.sender,
            "recipients": _json_loads(self.recipients_json, []),
            "cc": _json_loads(self.cc_json, []),
            "subject": self.subject,
            "sent_at": self.sent_at.isoformat() if self.sent_at else None,
            "has_attachments": bool(self.has_attachments),
            "attachment_names": _json_loads(self.attachment_names_json, []),
            "labels": _json_loads(self.labels_json, []),
            "in_reply_to": self.in_reply_to,
            "is_bulk_or_list": bool(self.is_bulk_or_list),
            "screening_outcome": self.screening_outcome,
            "screening_reason": self.screening_reason,
            "processing_state": self.processing_state,
            "processing_attempts": self.processing_attempts,
            "last_error": self.last_error,
            "source_status": self.source_status,
            "categories": _json_loads(self.categories_json, []),
            "intent": self.intent,
            "response_needed": bool(self.response_needed),
            "urgency_level": self.urgency_level,
            "created_at": self.created_at.isoformat() if self.created_at else None,
            "updated_at": self.updated_at.isoformat() if self.updated_at else None,
        }


class EmailThreadMemory(Base):
    """Level A — Conversation-level Email Memory (one updatable record per thread)."""

    __tablename__ = "email_thread_memories"
    __table_args__ = (
        UniqueConstraint(
            "user_id",
            "provider",
            "source_account_id",
            "external_thread_id",
            name="uq_email_thread_mem_identity",
        ),
        Index("ix_email_thread_mem_user_updated", "user_id", "updated_at"),
    )

    id = Column(Uuid(as_uuid=True), primary_key=True, default=uuid.uuid4)
    user_id = Column(String(120), ForeignKey("users.id", ondelete="CASCADE"), nullable=False, index=True)
    account_id = Column(Uuid(as_uuid=True), ForeignKey("email_accounts.id", ondelete="SET NULL"), nullable=True)
    provider = Column(String(40), nullable=False, default="gmail")
    source_account_id = Column(String(120), nullable=False)
    external_thread_id = Column(String(255), nullable=False)
    subject = Column(String(512), nullable=False, default="")
    message_ids_json = Column(Text, nullable=False, default="[]")
    summary = Column(Text, nullable=False, default="")
    purpose = Column(String(120), nullable=True)
    thread_status = Column(String(40), nullable=False, default="active")
    expected_responder = Column(String(120), nullable=True)
    categories_json = Column(Text, nullable=False, default="[]")
    source_status = Column(String(30), nullable=False, default="available")
    last_message_at = Column(DateTime, nullable=True)
    created_at = Column(DateTime, default=utcnow)
    updated_at = Column(DateTime, default=utcnow, onupdate=utcnow)

    def to_dict(self) -> dict[str, Any]:
        return {
            "id": str(self.id),
            "user_id": self.user_id,
            "account_id": str(self.account_id) if self.account_id else None,
            "provider": self.provider,
            "source_account_id": self.source_account_id,
            "external_thread_id": self.external_thread_id,
            "subject": self.subject,
            "message_ids": _json_loads(self.message_ids_json, []),
            "summary": self.summary,
            "purpose": self.purpose,
            "thread_status": self.thread_status,
            "expected_responder": self.expected_responder,
            "categories": _json_loads(self.categories_json, []),
            "source_status": self.source_status,
            "last_message_at": self.last_message_at.isoformat() if self.last_message_at else None,
            "created_at": self.created_at.isoformat() if self.created_at else None,
            "updated_at": self.updated_at.isoformat() if self.updated_at else None,
        }


class EmailKnowledgeRecord(Base):
    """
    Level B — Individual structured knowledge records scoped to a thread.
    Keeps record_status, source_status, and certainty strictly orthogonal.
    """

    __tablename__ = "email_knowledge_records"
    __table_args__ = (
        Index("ix_email_know_user_thread_status", "user_id", "external_thread_id", "record_status"),
        Index("ix_email_know_thread_topic", "thread_memory_id", "topic_key"),
    )

    id = Column(Uuid(as_uuid=True), primary_key=True, default=uuid.uuid4)
    user_id = Column(String(120), ForeignKey("users.id", ondelete="CASCADE"), nullable=False, index=True)
    thread_memory_id = Column(
        Uuid(as_uuid=True),
        ForeignKey("email_thread_memories.id", ondelete="CASCADE"),
        nullable=False,
    )
    provider = Column(String(40), nullable=False, default="gmail")
    source_account_id = Column(String(120), nullable=False)
    external_thread_id = Column(String(255), nullable=False)
    external_message_ids_json = Column(Text, nullable=False, default="[]")
    record_type = Column(String(40), nullable=False, default="fact")
    topic_key = Column(String(120), nullable=False)
    summary = Column(Text, nullable=False)
    owner = Column(String(40), nullable=False, default="unknown")
    due_date_text = Column(String(120), nullable=True)
    due_at_iso = Column(String(80), nullable=True)
    timezone_ambiguous = Column(Boolean, nullable=False, default=False)

    # Orthogonal status dimensions
    record_status = Column(String(30), nullable=False, default="current")
    superseded_by_id = Column(Uuid(as_uuid=True), nullable=True)
    source_status = Column(String(30), nullable=False, default="available")
    certainty = Column(String(30), nullable=False, default="inferred")

    extraction_timestamp = Column(DateTime, default=utcnow)
    created_at = Column(DateTime, default=utcnow)
    updated_at = Column(DateTime, default=utcnow, onupdate=utcnow)

    def to_dict(self) -> dict[str, Any]:
        return {
            "id": str(self.id),
            "user_id": self.user_id,
            "thread_memory_id": str(self.thread_memory_id),
            "provider": self.provider,
            "source_account_id": self.source_account_id,
            "external_thread_id": self.external_thread_id,
            "external_message_ids": _json_loads(self.external_message_ids_json, []),
            "record_type": self.record_type,
            "topic_key": self.topic_key,
            "summary": self.summary,
            "owner": self.owner,
            "due_date_text": self.due_date_text,
            "due_at_iso": self.due_at_iso,
            "timezone_ambiguous": bool(self.timezone_ambiguous),
            "record_status": self.record_status,
            "superseded_by_id": str(self.superseded_by_id) if self.superseded_by_id else None,
            "source_status": self.source_status,
            "certainty": self.certainty,
            "extraction_timestamp": (
                self.extraction_timestamp.isoformat() if self.extraction_timestamp else None
            ),
            "created_at": self.created_at.isoformat() if self.created_at else None,
            "updated_at": self.updated_at.isoformat() if self.updated_at else None,
        }


class EmailFollowUp(Base):
    """Pending follow-up tracking in Email Memory (Waiting for User vs Waiting for Other)."""

    __tablename__ = "email_follow_ups"
    __table_args__ = (
        Index("ix_email_follow_up_user_status_dir", "user_id", "status", "direction"),
        Index("ix_email_follow_up_thread", "user_id", "external_thread_id"),
    )

    id = Column(Uuid(as_uuid=True), primary_key=True, default=uuid.uuid4)
    user_id = Column(String(120), ForeignKey("users.id", ondelete="CASCADE"), nullable=False, index=True)
    provider = Column(String(40), nullable=False, default="gmail")
    source_account_id = Column(String(120), nullable=False)
    external_thread_id = Column(String(255), nullable=False)
    source_message_ids_json = Column(Text, nullable=False, default="[]")
    topic_key = Column(String(120), nullable=False, default="general_reply")
    direction = Column(String(30), nullable=False, default="waiting_for_user")
    counterparty = Column(String(255), nullable=True)
    expected_responder = Column(String(255), nullable=True)
    last_sender = Column(String(255), nullable=True)
    reason = Column(Text, nullable=False)
    follow_up_date = Column(Date, nullable=True)
    date_certainty = Column(String(20), nullable=False, default="none")
    status = Column(String(30), nullable=False, default="open")
    source_status = Column(String(30), nullable=False, default="available")
    resolution_note = Column(String(300), nullable=True)
    resolved_by_message_id = Column(String(255), nullable=True)
    promoted_task_id = Column(Uuid(as_uuid=True), ForeignKey("tasks.id", ondelete="SET NULL"), nullable=True)
    created_at = Column(DateTime, default=utcnow)
    updated_at = Column(DateTime, default=utcnow, onupdate=utcnow)

    def to_dict(self) -> dict[str, Any]:
        return {
            "id": str(self.id),
            "user_id": self.user_id,
            "provider": self.provider,
            "source_account_id": self.source_account_id,
            "external_thread_id": self.external_thread_id,
            "source_message_ids": _json_loads(self.source_message_ids_json, []),
            "topic_key": self.topic_key,
            "direction": self.direction,
            "counterparty": self.counterparty,
            "expected_responder": self.expected_responder,
            "last_sender": self.last_sender,
            "reason": self.reason,
            "follow_up_date": self.follow_up_date.isoformat() if self.follow_up_date else None,
            "date_certainty": self.date_certainty,
            "status": self.status,
            "source_status": self.source_status,
            "resolution_note": self.resolution_note,
            "resolved_by_message_id": self.resolved_by_message_id,
            "promoted_task_id": str(self.promoted_task_id) if self.promoted_task_id else None,
            "created_at": self.created_at.isoformat() if self.created_at else None,
            "updated_at": self.updated_at.isoformat() if self.updated_at else None,
        }


class EmailTaskProposal(Base):
    """User-approval gate for creating, updating, or cancelling tasks derived from email."""

    __tablename__ = "email_task_proposals"
    __table_args__ = (
        UniqueConstraint("user_id", "dedup_key", name="uq_email_proposal_user_dedup"),
        Index("ix_email_proposal_user_status", "user_id", "status"),
    )

    id = Column(Uuid(as_uuid=True), primary_key=True, default=uuid.uuid4)
    user_id = Column(String(120), ForeignKey("users.id", ondelete="CASCADE"), nullable=False, index=True)
    provider = Column(String(40), nullable=False, default="gmail")
    source_account_id = Column(String(120), nullable=False)
    external_thread_id = Column(String(255), nullable=False)
    source_message_ids_json = Column(Text, nullable=False, default="[]")
    knowledge_record_id = Column(Uuid(as_uuid=True), nullable=True)
    follow_up_id = Column(Uuid(as_uuid=True), nullable=True)
    target_task_id = Column(Uuid(as_uuid=True), ForeignKey("tasks.id", ondelete="SET NULL"), nullable=True)
    proposal_kind = Column(String(30), nullable=False, default="create")
    topic_key = Column(String(120), nullable=False, default="action")
    title = Column(String(255), nullable=False)
    description = Column(Text, nullable=True)
    proposed_due_date = Column(String(20), nullable=True)
    proposed_due_time = Column(String(10), nullable=True)
    proposed_timezone = Column(String(60), nullable=True)
    due_date_text = Column(String(120), nullable=True)
    timezone_ambiguous = Column(Boolean, nullable=False, default=False)
    priority = Column(String(20), nullable=False, default="medium")
    certainty = Column(String(30), nullable=False, default="requested")
    owner = Column(String(40), nullable=False, default="user")
    status = Column(String(20), nullable=False, default="pending")
    dedup_key = Column(String(120), nullable=False)
    created_at = Column(DateTime, default=utcnow)
    updated_at = Column(DateTime, default=utcnow, onupdate=utcnow)

    def to_dict(self) -> dict[str, Any]:
        return {
            "id": str(self.id),
            "user_id": self.user_id,
            "provider": self.provider,
            "source_account_id": self.source_account_id,
            "external_thread_id": self.external_thread_id,
            "source_message_ids": _json_loads(self.source_message_ids_json, []),
            "knowledge_record_id": str(self.knowledge_record_id) if self.knowledge_record_id else None,
            "follow_up_id": str(self.follow_up_id) if self.follow_up_id else None,
            "target_task_id": str(self.target_task_id) if self.target_task_id else None,
            "proposal_kind": self.proposal_kind,
            "topic_key": self.topic_key,
            "title": self.title,
            "description": self.description,
            "proposed_due_date": self.proposed_due_date,
            "proposed_due_time": self.proposed_due_time,
            "proposed_timezone": self.proposed_timezone,
            "due_date_text": self.due_date_text,
            "timezone_ambiguous": bool(self.timezone_ambiguous),
            "priority": self.priority,
            "certainty": self.certainty,
            "owner": self.owner,
            "status": self.status,
            "created_at": self.created_at.isoformat() if self.created_at else None,
            "updated_at": self.updated_at.isoformat() if self.updated_at else None,
        }


class EmailNotification(Base):
    """Deduplicated in-app notifications & missed-important review items."""

    __tablename__ = "email_notifications"
    __table_args__ = (
        UniqueConstraint(
            "user_id",
            "source_account_id",
            "external_message_id",
            "level",
            name="uq_email_notif_dedup",
        ),
        Index("ix_email_notif_user_read", "user_id", "is_read", "created_at"),
    )

    id = Column(Uuid(as_uuid=True), primary_key=True, default=uuid.uuid4)
    user_id = Column(String(120), ForeignKey("users.id", ondelete="CASCADE"), nullable=False, index=True)
    provider = Column(String(40), nullable=False, default="gmail")
    source_account_id = Column(String(120), nullable=False)
    external_thread_id = Column(String(255), nullable=False)
    external_message_id = Column(String(255), nullable=False)
    level = Column(String(30), nullable=False, default="important")
    title = Column(String(255), nullable=False)
    summary = Column(Text, nullable=False, default="")
    is_read = Column(Boolean, nullable=False, default=False)
    is_dismissed = Column(Boolean, nullable=False, default=False)
    created_at = Column(DateTime, default=utcnow)

    def to_dict(self) -> dict[str, Any]:
        return {
            "id": str(self.id),
            "user_id": self.user_id,
            "provider": self.provider,
            "source_account_id": self.source_account_id,
            "external_thread_id": self.external_thread_id,
            "external_message_id": self.external_message_id,
            "level": self.level,
            "title": self.title,
            "summary": self.summary,
            "is_read": bool(self.is_read),
            "is_dismissed": bool(self.is_dismissed),
            "created_at": self.created_at.isoformat() if self.created_at else None,
        }


class EmailContactContext(Base):
    """Phase 4B — Lightweight recurring-contact context."""

    __tablename__ = "email_contact_contexts"
    __table_args__ = (
        UniqueConstraint("user_id", "email_address", name="uq_email_contact_user_addr"),
    )

    id = Column(Uuid(as_uuid=True), primary_key=True, default=uuid.uuid4)
    user_id = Column(String(120), ForeignKey("users.id", ondelete="CASCADE"), nullable=False, index=True)
    email_address = Column(String(255), nullable=False)
    display_name = Column(String(255), nullable=True)
    organization = Column(String(255), nullable=True)
    role = Column(String(150), nullable=True)
    context_summary = Column(Text, nullable=True)
    thread_ids_json = Column(Text, nullable=False, default="[]")
    interaction_count = Column(Integer, nullable=False, default=1)
    last_interaction_at = Column(DateTime, nullable=True)
    user_corrected = Column(Boolean, nullable=False, default=False)
    created_at = Column(DateTime, default=utcnow)
    updated_at = Column(DateTime, default=utcnow, onupdate=utcnow)

    def to_dict(self) -> dict[str, Any]:
        return {
            "id": str(self.id),
            "user_id": self.user_id,
            "email_address": self.email_address,
            "display_name": self.display_name,
            "organization": self.organization,
            "role": self.role,
            "context_summary": self.context_summary,
            "thread_ids": _json_loads(self.thread_ids_json, []),
            "interaction_count": self.interaction_count,
            "last_interaction_at": (
                self.last_interaction_at.isoformat() if self.last_interaction_at else None
            ),
            "user_corrected": bool(self.user_corrected),
            "created_at": self.created_at.isoformat() if self.created_at else None,
            "updated_at": self.updated_at.isoformat() if self.updated_at else None,
        }


class EmailCrossThreadLink(Base):
    """Phase 4B — Inferred links between separate provider threads covering the same topic."""

    __tablename__ = "email_cross_thread_links"
    __table_args__ = (
        UniqueConstraint(
            "user_id",
            "source_account_id",
            "thread_id_a",
            "thread_id_b",
            name="uq_email_thread_link_pair",
        ),
    )

    id = Column(Uuid(as_uuid=True), primary_key=True, default=uuid.uuid4)
    user_id = Column(String(120), ForeignKey("users.id", ondelete="CASCADE"), nullable=False, index=True)
    provider = Column(String(40), nullable=False, default="gmail")
    source_account_id = Column(String(120), nullable=False)
    thread_id_a = Column(String(255), nullable=False)
    thread_id_b = Column(String(255), nullable=False)
    topic_label = Column(String(180), nullable=False)
    rationale = Column(Text, nullable=True)
    is_inferred = Column(Boolean, nullable=False, default=True)
    status = Column(String(30), nullable=False, default="active")
    created_at = Column(DateTime, default=utcnow)
    updated_at = Column(DateTime, default=utcnow, onupdate=utcnow)

    def to_dict(self) -> dict[str, Any]:
        return {
            "id": str(self.id),
            "user_id": self.user_id,
            "provider": self.provider,
            "source_account_id": self.source_account_id,
            "thread_id_a": self.thread_id_a,
            "thread_id_b": self.thread_id_b,
            "topic_label": self.topic_label,
            "rationale": self.rationale,
            "is_inferred": bool(self.is_inferred),
            "status": self.status,
            "created_at": self.created_at.isoformat() if self.created_at else None,
            "updated_at": self.updated_at.isoformat() if self.updated_at else None,
        }


class EmailPendingAction(Base):
    """Application-level approval gate for outbound mail (send, reply, reply-all, forward)."""

    __tablename__ = "email_pending_actions"
    __table_args__ = (
        Index("ix_email_pending_action_user_status", "user_id", "status"),
        Index(
            "ix_email_pending_action_user_chat_status",
            "user_id",
            "chat_thread_id",
            "status",
        ),
    )

    id = Column(Uuid(as_uuid=True), primary_key=True, default=uuid.uuid4)
    user_id = Column(String(120), ForeignKey("users.id", ondelete="CASCADE"), nullable=False, index=True)
    account_id = Column(Uuid(as_uuid=True), ForeignKey("email_accounts.id", ondelete="CASCADE"), nullable=False)
    chat_thread_id = Column(String(120), nullable=True)
    action_type = Column(String(20), nullable=False, default="send")
    to_json = Column(Text, nullable=False, default="[]")
    cc_json = Column(Text, nullable=False, default="[]")
    bcc_json = Column(Text, nullable=False, default="[]")
    subject = Column(String(512), nullable=False, default="")
    body = Column(Text, nullable=False, default="")
    external_thread_id = Column(String(255), nullable=True)
    in_reply_to = Column(String(255), nullable=True)
    references_header = Column(Text, nullable=True)
    provider_draft_id = Column(String(255), nullable=True)
    client_message_id = Column(String(255), nullable=True)
    sent_message_id = Column(String(255), nullable=True)
    status = Column(String(30), nullable=False, default="pending")
    claimed_at = Column(DateTime, nullable=True)
    last_error = Column(String(300), nullable=True)
    expires_at = Column(DateTime, nullable=False)
    created_at = Column(DateTime, default=utcnow)
    updated_at = Column(DateTime, default=utcnow, onupdate=utcnow)

    def to_dict(self) -> dict[str, Any]:
        return {
            "id": str(self.id),
            "user_id": self.user_id,
            "account_id": str(self.account_id),
            "chat_thread_id": self.chat_thread_id,
            "action_type": self.action_type,
            "to": _json_loads(self.to_json, []),
            "cc": _json_loads(self.cc_json, []),
            "bcc": _json_loads(self.bcc_json, []),
            "subject": self.subject,
            "body": self.body,
            "external_thread_id": self.external_thread_id,
            "in_reply_to": self.in_reply_to,
            "provider_draft_id": self.provider_draft_id,
            "sent_message_id": self.sent_message_id,
            "status": self.status,
            "claimed_at": self.claimed_at.isoformat() if self.claimed_at else None,
            "last_error": self.last_error,
            "expires_at": self.expires_at.isoformat() if self.expires_at else None,
            "created_at": self.created_at.isoformat() if self.created_at else None,
            "updated_at": self.updated_at.isoformat() if self.updated_at else None,
        }
