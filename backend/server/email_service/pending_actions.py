"""
Amica — Shared Outbound Email Pending-Action Lifecycle Helpers
Single source of truth for both Chat and the Email panel:
- Centralized expiry sweep (scrubbing body on expiry).
- Atomic conditional `pending|failed -> sending` claim to prevent duplicate sends.
- Safe terminal transitions (`sent`, `cancelled`, `expired`) that always scrub `body`.
- Ambiguous provider outcomes stay in `send_unknown` (never blindly retried).
- Backend recipient validation & partial-update clearing semantics.
"""

from __future__ import annotations

import email.utils
import json
import re
import uuid
from dataclasses import dataclass
from datetime import datetime, timedelta
from typing import Any, Optional

from sqlalchemy import and_, update

from database import get_db_session, parse_uuid, utcnow

from .models import (
    ACTIVE_PENDING_ACTION_STATUSES,
    EmailPendingAction,
)
from .security import sanitize_header_value, sanitize_log_error

_EMAIL_ADDR_RE = re.compile(r"^[^@\s<>\r\n]+@[^@\s<>\r\n]+\.[^@\s<>\r\n]+$")
_TERMINAL_SCRUB_STATUSES = frozenset({"sent", "cancelled", "expired"})
_CLAIMABLE_STATUSES = ("pending", "failed")
_CANCELLABLE_STATUSES = ("pending", "failed", "send_unknown")
_DEFAULT_TTL_HOURS = 24


class PendingActionConflictError(Exception):
    """Structured lifecycle conflict error mapped cleanly to HTTP 400/409/410."""

    def __init__(
        self,
        *,
        http_status: int,
        code: str,
        message: str,
        action_status: Optional[str] = None,
    ) -> None:
        super().__init__(message)
        self.http_status = http_status
        self.code = code
        self.message = message
        self.action_status = action_status


@dataclass
class ClaimedPendingAction:
    id: str
    account_id: str
    chat_thread_id: Optional[str]
    action_type: str
    to: list[str]
    cc: list[str]
    bcc: list[str]
    subject: str
    body: str
    external_thread_id: Optional[str]
    in_reply_to: Optional[str]
    provider_draft_id: Optional[str]
    client_message_id: str


def _parse_json_list(raw: Any) -> list[str]:
    if not raw:
        return []
    if isinstance(raw, list):
        return [str(x) for x in raw]
    try:
        parsed = json.loads(raw)
        return [str(x) for x in parsed] if isinstance(parsed, list) else []
    except Exception:
        return []


def validate_email_recipients(
    addresses: list[str],
    *,
    field_name: str = "to",
    required: bool = False,
) -> list[str]:
    """Sanitize and validate a list of recipient email addresses (supports 'Name <addr>')."""
    cleaned: list[str] = []
    for raw in addresses or []:
        text = str(raw or "").strip()
        if not text:
            continue
        if "\r" in text or "\n" in text:
            raise PendingActionConflictError(
                http_status=400,
                code="invalid_recipients",
                message=f"Invalid newline character in '{field_name}' recipient address.",
            )
        safe = sanitize_header_value(text, 255)
        _, addr = email.utils.parseaddr(safe)
        candidate = (addr or "").strip()
        if not candidate or not _EMAIL_ADDR_RE.match(candidate):
            raise PendingActionConflictError(
                http_status=400,
                code="invalid_recipients",
                message=f"Invalid email address in '{field_name}': {safe[:120]}",
            )
        cleaned.append(safe)

    if required and not cleaned:
        raise PendingActionConflictError(
            http_status=400,
            code="invalid_recipients",
            message="At least one valid recipient email address is required.",
        )
    return cleaned


def _conflict_for_status(status: str) -> PendingActionConflictError:
    if status == "sent":
        return PendingActionConflictError(
            http_status=409,
            code="action_already_resolved",
            message="This email has already been sent.",
            action_status="sent",
        )
    if status == "cancelled":
        return PendingActionConflictError(
            http_status=409,
            code="action_already_cancelled",
            message="This pending email was already cancelled.",
            action_status="cancelled",
        )
    if status == "sending":
        return PendingActionConflictError(
            http_status=409,
            code="action_currently_sending",
            message="This email is currently being sent.",
            action_status="sending",
        )
    if status == "send_unknown":
        return PendingActionConflictError(
            http_status=409,
            code="action_send_unknown",
            message=(
                "Previous send outcome could not be confirmed. Check Gmail Sent before "
                "retrying, then use Mark as Sent or Dismiss."
            ),
            action_status="send_unknown",
        )
    if status == "expired":
        return PendingActionConflictError(
            http_status=410,
            code="action_expired",
            message="This pending send action has expired and its draft body was scrubbed.",
            action_status="expired",
        )
    return PendingActionConflictError(
        http_status=409,
        code="action_state_conflict",
        message=f"Action cannot be modified while in status '{status}'.",
        action_status=status,
    )


def expire_pending_email_actions(
    *,
    now: Optional[datetime] = None,
    user_id: Optional[str] = None,
) -> int:
    """Deterministically expire overdue pending/failed actions and scrub their draft bodies."""
    ts = now or utcnow()
    with get_db_session() as session:
        conditions = [
            EmailPendingAction.status.in_(("pending", "failed")),
            EmailPendingAction.expires_at <= ts,
        ]
        if user_id is not None:
            conditions.append(EmailPendingAction.user_id == user_id)
        stmt = (
            update(EmailPendingAction)
            .where(and_(*conditions))
            .values(status="expired", body="", updated_at=ts)
        )
        res = session.execute(stmt)
        return int(res.rowcount or 0)


def create_pending_action_record(
    *,
    user_id: str,
    account_id: Any,
    action_type: str,
    to: list[str],
    cc: Optional[list[str]] = None,
    bcc: Optional[list[str]] = None,
    subject: str,
    body: str,
    chat_thread_id: Optional[str] = None,
    external_thread_id: Optional[str] = None,
    in_reply_to: Optional[str] = None,
    provider_draft_id: Optional[str] = None,
    ttl_hours: int = _DEFAULT_TTL_HOURS,
) -> dict[str, Any]:
    """Create a validated pending outbound email approval record."""
    clean_to = validate_email_recipients(to, field_name="to", required=True)
    clean_cc = validate_email_recipients(cc or [], field_name="cc", required=False)
    clean_bcc = validate_email_recipients(bcc or [], field_name="bcc", required=False)
    now = utcnow()
    clean_chat_tid = (chat_thread_id or "").strip() or None

    with get_db_session() as session:
        action = EmailPendingAction(
            user_id=user_id,
            account_id=account_id,
            chat_thread_id=clean_chat_tid,
            action_type=action_type,
            to_json=json.dumps(clean_to),
            cc_json=json.dumps(clean_cc),
            bcc_json=json.dumps(clean_bcc),
            subject=sanitize_header_value(subject, 512),
            body=body or "",
            external_thread_id=external_thread_id,
            in_reply_to=in_reply_to,
            provider_draft_id=provider_draft_id,
            status="pending",
            expires_at=now + timedelta(hours=ttl_hours),
            created_at=now,
            updated_at=now,
        )
        session.add(action)
        session.flush()
        return action.to_dict()


def list_pending_action_records(
    user_id: str,
    *,
    status: str = "pending",
    chat_thread_id: Optional[str] = None,
    include_in_flight: bool = True,
    limit: int = 50,
    ascending: bool = False,
) -> list[dict[str, Any]]:
    """Run lazy expiry cleanup and return pending actions strictly scoped to user (and thread)."""
    expire_pending_email_actions(user_id=user_id)
    with get_db_session() as session:
        q = session.query(EmailPendingAction).filter(EmailPendingAction.user_id == user_id)
        if chat_thread_id is not None:
            q = q.filter(EmailPendingAction.chat_thread_id == chat_thread_id)
        if status == "active" or (status == "pending" and include_in_flight):
            q = q.filter(EmailPendingAction.status.in_(ACTIVE_PENDING_ACTION_STATUSES))
        elif status != "all":
            q = q.filter(EmailPendingAction.status == status)
        order_col = (
            EmailPendingAction.created_at.asc()
            if ascending
            else EmailPendingAction.created_at.desc()
        )
        rows = q.order_by(order_col).limit(max(1, min(100, limit))).all()
        return [r.to_dict() for r in rows]


def claim_pending_action_for_send(
    *,
    user_id: str,
    action_id: str,
    fields_set: set[str],
    to: Optional[list[str]] = None,
    cc: Optional[list[str]] = None,
    bcc: Optional[list[str]] = None,
    subject: Optional[str] = None,
    body: Optional[str] = None,
) -> ClaimedPendingAction:
    """
    Atomically transition `pending|failed -> sending` using a conditional UPDATE
    so simultaneous clicks can NEVER both send the same email.

    Partial-update semantics driven by `fields_set`:
    - Omitted field -> preserve stored value.
    - Explicit empty ("" or []) -> clear stored value (`to` cannot be cleared).
    - Non-empty -> replace stored value.
    """
    uid = parse_uuid(action_id)
    if uid is None:
        raise PendingActionConflictError(
            http_status=400,
            code="invalid_action_id",
            message="Invalid pending action ID.",
        )

    now = utcnow()
    # Cleanly expire any overdue row first so expired body is scrubbed consistently.
    expire_pending_email_actions(now=now, user_id=user_id)

    with get_db_session() as session:
        existing = (
            session.query(EmailPendingAction)
            .filter(EmailPendingAction.id == uid, EmailPendingAction.user_id == user_id)
            .first()
        )
        if existing is None:
            raise PendingActionConflictError(
                http_status=404,
                code="action_not_found",
                message="Pending email action not found.",
            )
        if existing.status not in _CLAIMABLE_STATUSES:
            raise _conflict_for_status(existing.status)

        orig_to = _parse_json_list(existing.to_json)
        orig_cc = _parse_json_list(existing.cc_json)
        orig_bcc = _parse_json_list(existing.bcc_json)
        orig_subject = existing.subject or ""
        orig_body = existing.body or ""

        eff_to = (
            validate_email_recipients(to or [], field_name="to", required=True)
            if "to" in fields_set and to is not None
            else orig_to
        )
        if "to" in fields_set and to is None:
            raise PendingActionConflictError(
                http_status=400,
                code="invalid_recipients",
                message="At least one valid recipient email address is required.",
            )
        eff_cc = (
            validate_email_recipients(cc or [], field_name="cc", required=False)
            if "cc" in fields_set
            else orig_cc
        )
        eff_bcc = (
            validate_email_recipients(bcc or [], field_name="bcc", required=False)
            if "bcc" in fields_set
            else orig_bcc
        )
        eff_subject = (
            sanitize_header_value(subject or "", 512)
            if "subject" in fields_set
            else orig_subject
        )
        eff_body = (body or "") if "body" in fields_set else orig_body

        # Re-validate stored recipients too (defense in depth)
        eff_to = validate_email_recipients(eff_to, field_name="to", required=True)

        modified = (
            eff_to != orig_to
            or eff_cc != orig_cc
            or eff_bcc != orig_bcc
            or eff_subject != orig_subject
            or eff_body != orig_body
        )
        eff_draft_id = None if modified else existing.provider_draft_id
        client_msg_id = existing.client_message_id or f"<amica-{uuid.uuid4()}@amica.local>"

        stmt = (
            update(EmailPendingAction)
            .where(
                and_(
                    EmailPendingAction.id == uid,
                    EmailPendingAction.user_id == user_id,
                    EmailPendingAction.status.in_(_CLAIMABLE_STATUSES),
                    EmailPendingAction.expires_at > now,
                )
            )
            .values(
                status="sending",
                claimed_at=now,
                last_error=None,
                to_json=json.dumps(eff_to),
                cc_json=json.dumps(eff_cc),
                bcc_json=json.dumps(eff_bcc),
                subject=eff_subject,
                body=eff_body,
                provider_draft_id=eff_draft_id,
                client_message_id=client_msg_id,
                updated_at=now,
            )
        )
        res = session.execute(stmt)
        if int(res.rowcount or 0) != 1:
            # Another concurrent request claimed/resolved/expired it right before us.
            refreshed = (
                session.query(EmailPendingAction)
                .filter(EmailPendingAction.id == uid, EmailPendingAction.user_id == user_id)
                .first()
            )
            if refreshed is None:
                raise PendingActionConflictError(
                    http_status=404,
                    code="action_not_found",
                    message="Pending email action not found.",
                )
            raise _conflict_for_status(refreshed.status)

        return ClaimedPendingAction(
            id=str(existing.id),
            account_id=str(existing.account_id),
            chat_thread_id=existing.chat_thread_id,
            action_type=existing.action_type,
            to=eff_to,
            cc=eff_cc,
            bcc=eff_bcc,
            subject=eff_subject,
            body=eff_body,
            external_thread_id=existing.external_thread_id,
            in_reply_to=existing.in_reply_to,
            provider_draft_id=eff_draft_id,
            client_message_id=client_msg_id,
        )


def finalize_pending_action(
    *,
    user_id: str,
    action_id: str,
    new_status: str,
    sent_message_id: Optional[str] = None,
    last_error: Optional[str] = None,
) -> dict[str, Any]:
    """Persist the outcome of a claimed action, scrubbing `body` on terminal states."""
    uid = parse_uuid(action_id)
    now = utcnow()
    values: dict[str, Any] = {
        "status": new_status,
        "updated_at": now,
    }
    if sent_message_id is not None:
        values["sent_message_id"] = sent_message_id
    if last_error is not None:
        values["last_error"] = sanitize_log_error(last_error)[:300]
    elif new_status == "sent":
        values["last_error"] = None
    if new_status in _TERMINAL_SCRUB_STATUSES:
        values["body"] = ""

    with get_db_session() as session:
        if uid is not None:
            session.execute(
                update(EmailPendingAction)
                .where(
                    and_(
                        EmailPendingAction.id == uid,
                        EmailPendingAction.user_id == user_id,
                    )
                )
                .values(**values)
            )
            row = (
                session.query(EmailPendingAction)
                .filter(EmailPendingAction.id == uid, EmailPendingAction.user_id == user_id)
                .first()
            )
            if row is not None:
                return row.to_dict()
    return {"id": action_id, "status": new_status, "body": "" if new_status in _TERMINAL_SCRUB_STATUSES else ""}


def cancel_pending_action_atomic(*, user_id: str, action_id: str) -> dict[str, Any]:
    """Atomically cancel a cancellable action and scrub its body."""
    uid = parse_uuid(action_id)
    if uid is None:
        raise PendingActionConflictError(
            http_status=400,
            code="invalid_action_id",
            message="Invalid pending action ID.",
        )

    now = utcnow()
    expire_pending_email_actions(now=now, user_id=user_id)

    with get_db_session() as session:
        stmt = (
            update(EmailPendingAction)
            .where(
                and_(
                    EmailPendingAction.id == uid,
                    EmailPendingAction.user_id == user_id,
                    EmailPendingAction.status.in_(_CANCELLABLE_STATUSES),
                )
            )
            .values(status="cancelled", body="", updated_at=now)
        )
        res = session.execute(stmt)
        if int(res.rowcount or 0) != 1:
            row = (
                session.query(EmailPendingAction)
                .filter(EmailPendingAction.id == uid, EmailPendingAction.user_id == user_id)
                .first()
            )
            if row is None:
                raise PendingActionConflictError(
                    http_status=404,
                    code="action_not_found",
                    message="Pending action not found.",
                )
            raise _conflict_for_status(row.status)

        row = (
            session.query(EmailPendingAction)
            .filter(EmailPendingAction.id == uid, EmailPendingAction.user_id == user_id)
            .first()
        )
        return row.to_dict() if row else {"id": action_id, "status": "cancelled"}


def mark_pending_action_sent_manual(*, user_id: str, action_id: str) -> dict[str, Any]:
    """Allow the user to reconcile a `send_unknown` action after verifying Gmail Sent."""
    uid = parse_uuid(action_id)
    if uid is None:
        raise PendingActionConflictError(
            http_status=400,
            code="invalid_action_id",
            message="Invalid pending action ID.",
        )

    now = utcnow()
    with get_db_session() as session:
        stmt = (
            update(EmailPendingAction)
            .where(
                and_(
                    EmailPendingAction.id == uid,
                    EmailPendingAction.user_id == user_id,
                    EmailPendingAction.status == "send_unknown",
                )
            )
            .values(status="sent", body="", last_error=None, updated_at=now)
        )
        res = session.execute(stmt)
        if int(res.rowcount or 0) != 1:
            row = (
                session.query(EmailPendingAction)
                .filter(EmailPendingAction.id == uid, EmailPendingAction.user_id == user_id)
                .first()
            )
            if row is None:
                raise PendingActionConflictError(
                    http_status=404,
                    code="action_not_found",
                    message="Pending action not found.",
                )
            raise _conflict_for_status(row.status)

        row = (
            session.query(EmailPendingAction)
            .filter(EmailPendingAction.id == uid, EmailPendingAction.user_id == user_id)
            .first()
        )
        return row.to_dict() if row else {"id": action_id, "status": "sent"}
