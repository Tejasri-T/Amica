"""
Amica — Email Integration FastAPI Router (`/email/*`)
Covers all v2.1 functional phases with strict application-level approval gates,
separate Email Memory controls, cross-layer deletion protection, and zero body/token leaks.
"""

from __future__ import annotations

import json
import logging
import re
from datetime import timedelta
from typing import Any, Literal, Optional

from fastapi import APIRouter, Depends, HTTPException, Query
from fastapi.responses import HTMLResponse, JSONResponse
from pydantic import BaseModel, Field

from database import get_db_session, parse_uuid, resolve_timezone, utcnow

from .analyzer import compose_or_refine_email
from .gmail_adapter import get_provider_adapter
from .memory_store import (
    approve_task_proposal,
    clear_all_email_memory,
    delete_knowledge_record,
    delete_thread_memory,
    dismiss_task_proposal,
    get_email_briefing_signals,
    get_thread_memory_detail,
    list_contacts,
    list_cross_thread_links,
    list_follow_ups,
    list_task_proposals,
    list_thread_memories,
    mark_account_disconnected,
    promote_follow_up_to_task,
    prune_email_memory,
    update_contact,
    update_cross_thread_link,
    update_follow_up_status,
    update_knowledge_record,
)
from .models import (
    ALLOWED_ALERT_THRESHOLDS,
    EmailAccount,
    EmailMessageMeta,
    EmailNotification,
)
from .pending_actions import (
    PendingActionConflictError,
    cancel_pending_action_atomic,
    claim_pending_action_for_send,
    create_pending_action_record,
    finalize_pending_action,
    list_pending_action_records,
    mark_pending_action_sent_manual,
)
from .provider import (
    DraftRequest,
    ProviderAccessRevokedError,
    ProviderConfigError,
    ProviderNotFoundError,
    SearchFilter,
)
from .security import (
    decrypt_secret,
    encrypt_secret,
    get_ephemeral_cache,
    get_oauth_state_store,
    sanitize_header_value,
    sanitize_log_error,
)
from .sync_engine import (
    fetch_original_ephemeral,
    is_account_syncing,
    load_and_refresh_tokens,
    run_account_sync,
)

logger = logging.getLogger("amica.email.router")

router = APIRouter(prefix="/email", tags=["email"])


def _get_user_id() -> str:
    """Resolve active user ID (consistent with main.get_current_user_id stub)."""
    return "default_user"


def _get_primary_account(user_id: str, *, include_disconnected: bool = True) -> Optional[dict[str, Any]]:
    with get_db_session() as session:
        q = session.query(EmailAccount).filter(EmailAccount.user_id == user_id)
        if not include_disconnected:
            q = q.filter(EmailAccount.status != "disconnected")
        acct = q.order_by(EmailAccount.updated_at.desc()).first()
        return acct.to_dict() if acct else None


def _get_active_account_or_404(user_id: str) -> dict[str, Any]:
    acct = _get_primary_account(user_id, include_disconnected=False)
    if acct is None:
        raise HTTPException(status_code=404, detail="No connected email account found.")
    return acct


# ---------------------------------------------------------------------------
# Request Schemas
# ---------------------------------------------------------------------------
class EmailSettingsUpdateRequest(BaseModel):
    check_interval_minutes: Optional[int] = Field(default=None, ge=15, le=1440)
    monitoring_paused: Optional[bool] = None
    in_app_alerts_enabled: Optional[bool] = None
    alert_threshold: Optional[Literal["urgent_important", "important", "none"]] = None
    history_window_days: Optional[int] = Field(default=None, ge=1, le=90)


class EmailDisconnectRequest(BaseModel):
    retain_memory: bool = True


class EmailSearchRequest(BaseModel):
    query: Optional[str] = None
    sender: Optional[str] = None
    recipient: Optional[str] = None
    date_from: Optional[str] = None
    date_to: Optional[str] = None
    include_sent: bool = True
    include_spam_trash: bool = False
    folder_role: Optional[str] = None
    limit: int = Field(default=20, ge=1, le=50)


class EmailComposeRequest(BaseModel):
    instruction: str
    action_type: Literal["compose", "reply", "reply_all", "forward", "refine"] = "compose"
    tone: str = "professional"
    recipient_context: str = ""
    current_draft: Optional[str] = None
    current_subject: Optional[str] = None
    external_thread_id: Optional[str] = None
    external_message_id: Optional[str] = None
    refinement_mode: Optional[str] = None


class EmailDraftSaveRequest(BaseModel):
    to: list[str]
    cc: list[str] = Field(default_factory=list)
    bcc: list[str] = Field(default_factory=list)
    subject: str = ""
    body: str = ""
    external_thread_id: Optional[str] = None
    in_reply_to: Optional[str] = None
    provider_draft_id: Optional[str] = None


class StageSendRequest(BaseModel):
    action_type: Literal["send", "reply", "reply_all", "forward"] = "send"
    to: list[str]
    cc: list[str] = Field(default_factory=list)
    bcc: list[str] = Field(default_factory=list)
    subject: str = ""
    body: str = ""
    external_thread_id: Optional[str] = None
    in_reply_to: Optional[str] = None
    provider_draft_id: Optional[str] = None


class ConfirmSendRequest(BaseModel):
    # Allow final user edits right inside the explicit confirmation modal
    to: Optional[list[str]] = None
    cc: Optional[list[str]] = None
    bcc: Optional[list[str]] = None
    subject: Optional[str] = None
    body: Optional[str] = None
    confirmed: bool = False


class KnowledgeUpdateRequest(BaseModel):
    summary: Optional[str] = None
    record_status: Optional[Literal["current", "superseded", "resolved", "dismissed"]] = None
    certainty: Optional[Literal["suggested", "requested", "promised", "confirmed", "inferred"]] = None


class FollowUpUpdateRequest(BaseModel):
    status: Literal["open", "resolved", "dismissed"]
    note: Optional[str] = None


class PromoteFollowUpRequest(BaseModel):
    title: Optional[str] = None
    due_date: Optional[str] = None
    priority: Literal["low", "medium", "high"] = "medium"


class ApproveProposalRequest(BaseModel):
    title: Optional[str] = None
    description: Optional[str] = None
    due_date: Optional[str] = None
    due_time: Optional[str] = None
    priority: Optional[Literal["low", "medium", "high"]] = None


class ContactUpdateRequest(BaseModel):
    display_name: Optional[str] = None
    organization: Optional[str] = None
    role: Optional[str] = None
    context_summary: Optional[str] = None


class ThreadLinkUpdateRequest(BaseModel):
    status: Literal["active", "confirmed", "dismissed"]


class PruneMemoryRequest(BaseModel):
    older_than_days: int = Field(default=90, ge=7, le=3650)


# ---------------------------------------------------------------------------
# Connection, OAuth & Defaults Status (Phase 1A / 3)
# ---------------------------------------------------------------------------
@router.get("/status")
async def get_email_status(user_id: str = Depends(_get_user_id)):
    adapter = get_provider_adapter("gmail")
    configured, missing_env = adapter.is_configured()
    acct = _get_primary_account(user_id, include_disconnected=True)
    briefing_signals = get_email_briefing_signals(user_id)

    with get_db_session() as session:
        unread_total = (
            session.query(EmailNotification)
            .filter(
                EmailNotification.user_id == user_id,
                EmailNotification.is_read.is_(False),
                EmailNotification.is_dismissed.is_(False),
            )
            .count()
        )
        msg_counts = {
            "total": session.query(EmailMessageMeta).filter(EmailMessageMeta.user_id == user_id).count(),
            "processed": session.query(EmailMessageMeta)
            .filter(EmailMessageMeta.user_id == user_id, EmailMessageMeta.processing_state == "processed")
            .count(),
            "skipped_noise": session.query(EmailMessageMeta)
            .filter(EmailMessageMeta.user_id == user_id, EmailMessageMeta.processing_state == "screened_skipped")
            .count(),
            "failed": session.query(EmailMessageMeta)
            .filter(EmailMessageMeta.user_id == user_id, EmailMessageMeta.processing_state == "failed")
            .count(),
        }

    is_connected = bool(acct and acct.get("status") != "disconnected")
    syncing = bool(acct and is_account_syncing(acct["id"]))
    return {
        "provider": "gmail",
        "oauth_configured": configured,
        "missing_env": missing_env,
        "connected": is_connected,
        "syncing": syncing,
        "account": acct,
        "defaults": {
            "monitoring_mode": "periodic",
            "check_interval_minutes": 180,
            "in_app_alerts_only": True,
            "event_driven_enabled": False,
            "history_window_days": 30,
        },
        "counts": {
            "unread_notifications": unread_total,
            "pending_task_proposals": briefing_signals["pending_task_proposals"],
            "open_waiting_for_user": briefing_signals["open_waiting_for_user"],
            "messages": msg_counts,
        },
        "ephemeral_cache_entries": get_ephemeral_cache().size(),
    }


@router.get("/oauth/url")
async def get_gmail_oauth_url(
    include_compose: bool = Query(default=True),
    user_id: str = Depends(_get_user_id),
):
    adapter = get_provider_adapter("gmail")
    configured, missing = adapter.is_configured()
    if not configured:
        raise HTTPException(
            status_code=503,
            detail=f"Gmail OAuth is not configured on the backend. Missing env var(s): {', '.join(missing)}",
        )
    state_token = get_oauth_state_store().issue(
        {"user_id": user_id, "provider": "gmail", "include_compose": include_compose}
    )
    url = adapter.build_auth_url(state=state_token, include_compose=include_compose)
    return {"auth_url": url, "include_compose": include_compose}


@router.get("/oauth/callback", response_class=HTMLResponse)
async def gmail_oauth_callback(
    code: Optional[str] = Query(default=None),
    state: Optional[str] = Query(default=None),
    error: Optional[str] = Query(default=None),
):
    if error:
        return HTMLResponse(
            content=f"<html><body style='font-family:sans-serif;background:#171f22;color:#e3eeec;padding:40px'><h2>Gmail connection cancelled</h2><p>{sanitize_header_value(error, 120)}</p><p>You may close this window and return to Amica.</p></body></html>",
            status_code=400,
        )
    state_payload = get_oauth_state_store().consume(state or "")
    if state_payload is None:
        return HTMLResponse(
            content="<html><body style='font-family:sans-serif;background:#171f22;color:#e3eeec;padding:40px'><h2>Invalid or expired OAuth session</h2><p>Please restart Gmail connection from Amica.</p></body></html>",
            status_code=400,
        )
    if not code:
        return HTMLResponse(
            content="<html><body style='font-family:sans-serif;background:#171f22;color:#e3eeec;padding:40px'><h2>Missing authorization code</h2></body></html>",
            status_code=400,
        )

    user_id = state_payload["user_id"]
    adapter = get_provider_adapter("gmail")
    try:
        tok = await adapter.exchange_code(code)
    except Exception as exc:
        return HTMLResponse(
            content=f"<html><body style='font-family:sans-serif;background:#171f22;color:#e3eeec;padding:40px'><h2>Failed to connect Gmail</h2><p>{sanitize_log_error(str(exc))}</p></body></html>",
            status_code=502,
        )

    token_blob = {
        "access_token": tok.access_token,
        "refresh_token": tok.refresh_token,
        "expires_at": tok.expires_at.isoformat() if tok.expires_at else None,
        "scopes": tok.scopes,
        "account_email": tok.account_email,
        "display_name": tok.display_name,
    }
    now = utcnow()
    with get_db_session() as session:
        existing = (
            session.query(EmailAccount)
            .filter(
                EmailAccount.user_id == user_id,
                EmailAccount.provider == "gmail",
                EmailAccount.account_email == tok.account_email,
            )
            .first()
        )
        if existing is None:
            existing = EmailAccount(
                user_id=user_id,
                provider="gmail",
                account_email=tok.account_email,
                display_name=tok.display_name,
                encrypted_tokens=encrypt_secret(json.dumps(token_blob)),
                scopes_json=json.dumps(tok.scopes),
                status="connected",
                monitoring_mode="periodic",
                check_interval_minutes=180,
                monitoring_paused=False,
                event_driven_enabled=False,
                in_app_alerts_enabled=True,
                alert_threshold="urgent_important",
                history_window_days=30,
                next_check_at=now + timedelta(minutes=180),
                created_at=now,
                updated_at=now,
            )
            session.add(existing)
        else:
            existing.display_name = tok.display_name or existing.display_name
            existing.encrypted_tokens = encrypt_secret(json.dumps(token_blob))
            existing.scopes_json = json.dumps(tok.scopes)
            existing.status = "connected"
            existing.monitoring_paused = False
            existing.next_check_at = now + timedelta(
                minutes=int(existing.check_interval_minutes or 180)
            )
            existing.last_error = None
            existing.updated_at = now

    return HTMLResponse(
        content=(
            "<html><body style='font-family:sans-serif;background:#171f22;color:#e3eeec;padding:40px'>"
            f"<h2>Gmail connected: {sanitize_header_value(tok.account_email, 120)}</h2>"
            "<p>Default monitoring: Periodic every 3 hours, in-app important-only alerts, event-driven off.</p>"
            "<p>You can close this tab and return to Amica.</p>"
            "</body></html>"
        )
    )


@router.patch("/settings")
async def update_email_settings(
    body: EmailSettingsUpdateRequest,
    user_id: str = Depends(_get_user_id),
):
    acct = _get_primary_account(user_id, include_disconnected=True)
    if acct is None:
        raise HTTPException(status_code=404, detail="No email account found.")
    if body.alert_threshold and body.alert_threshold not in ALLOWED_ALERT_THRESHOLDS:
        raise HTTPException(status_code=400, detail="Invalid alert_threshold")

    with get_db_session() as session:
        row = session.query(EmailAccount).filter(EmailAccount.id == parse_uuid(acct["id"])).first()
        if row is None:
            raise HTTPException(status_code=404, detail="Account not found.")
        if body.check_interval_minutes is not None:
            row.check_interval_minutes = body.check_interval_minutes
            if not row.monitoring_paused:
                row.next_check_at = utcnow() + timedelta(minutes=body.check_interval_minutes)
        if body.monitoring_paused is not None:
            row.monitoring_paused = body.monitoring_paused
            row.next_check_at = (
                None
                if body.monitoring_paused
                else utcnow() + timedelta(minutes=row.check_interval_minutes or 180)
            )
        if body.in_app_alerts_enabled is not None:
            row.in_app_alerts_enabled = body.in_app_alerts_enabled
        if body.alert_threshold is not None:
            row.alert_threshold = body.alert_threshold
        if body.history_window_days is not None:
            row.history_window_days = body.history_window_days
        row.updated_at = utcnow()
        session.flush()
        return {"account": row.to_dict()}


@router.post("/disconnect")
async def disconnect_email_account(
    body: EmailDisconnectRequest,
    user_id: str = Depends(_get_user_id),
):
    acct = _get_active_account_or_404(user_id)
    acct_uuid = parse_uuid(acct["id"])
    # Best-effort revoke tokens & clear ephemeral cache
    try:
        adapter = get_provider_adapter(acct["provider"])
        with get_db_session() as session:
            row = session.query(EmailAccount).filter(EmailAccount.id == acct_uuid).first()
            raw_tok = decrypt_secret(row.encrypted_tokens) if row and row.encrypted_tokens else ""
        if raw_tok:
            await adapter.revoke_tokens(json.loads(raw_tok))
    except Exception:
        logger.debug("Token revoke skipped during disconnect", exc_info=True)

    get_ephemeral_cache().clear_account(acct["id"])
    result = mark_account_disconnected(user_id, acct_uuid, retain_memory=body.retain_memory)
    return result


# ---------------------------------------------------------------------------
# Manual Sync & Minimal Metadata Listing (Phase 1A / 2 / 3)
# ---------------------------------------------------------------------------
@router.post("/sync")
async def trigger_manual_sync(
    metadata_only: bool = Query(default=False),
    user_id: str = Depends(_get_user_id),
):
    acct = _get_active_account_or_404(user_id)
    res = await run_account_sync(
        parse_uuid(acct["id"]),
        run_llm_analysis=not metadata_only,
    )
    return res


@router.get("/messages")
async def list_synced_messages(
    processing_state: Optional[str] = Query(default=None),
    folder_role: Optional[str] = Query(default=None),
    limit: int = Query(default=50, ge=1, le=200),
    user_id: str = Depends(_get_user_id),
):
    with get_db_session() as session:
        q = session.query(EmailMessageMeta).filter(EmailMessageMeta.user_id == user_id)
        if processing_state:
            q = q.filter(EmailMessageMeta.processing_state == processing_state)
        if folder_role:
            q = q.filter(EmailMessageMeta.folder_role == folder_role)
        rows = q.order_by(EmailMessageMeta.sent_at.desc().nullslast()).limit(limit).all()
        return {"messages": [r.to_dict() for r in rows], "count": len(rows)}


@router.post("/search")
async def search_provider_emails(
    body: EmailSearchRequest,
    user_id: str = Depends(_get_user_id),
):
    acct = _get_active_account_or_404(user_id)
    adapter = get_provider_adapter(acct["provider"])
    try:
        tokens = await load_and_refresh_tokens(parse_uuid(acct["id"]), adapter)
        sf = SearchFilter(
            query=body.query,
            sender=body.sender,
            recipient=body.recipient,
            date_from=body.date_from,
            date_to=body.date_to,
            include_sent=body.include_sent,
            include_spam_trash=body.include_spam_trash,
            folder_role=body.folder_role,
            limit=body.limit,
        )
        matches = await adapter.search_messages(tokens, sf)
    except ProviderAccessRevokedError as exc:
        raise HTTPException(status_code=401, detail=str(exc))
    except Exception as exc:
        raise HTTPException(status_code=502, detail=sanitize_log_error(str(exc)))

    return {
        "results": [
            {
                "external_message_id": m.external_message_id,
                "external_thread_id": m.external_thread_id,
                "folder_role": m.folder_role,
                "sender": m.sender,
                "recipients": m.recipients,
                "subject": m.subject,
                "sent_at": m.sent_at.isoformat() if m.sent_at else None,
                "has_attachments": m.has_attachments,
                "attachment_names": m.attachment_names,
                "labels": m.labels,
            }
            for m in matches
        ],
        "count": len(matches),
    }


@router.get("/messages/{external_message_id}")
async def read_original_message(
    external_message_id: str,
    user_id: str = Depends(_get_user_id),
):
    acct = _get_primary_account(user_id, include_disconnected=True)
    if acct is None or acct["status"] == "disconnected":
        return {
            "available": False,
            "source_status": "access_revoked",
            "external_message_id": external_message_id,
            "disclosure": "Account is disconnected. Original email cannot be retrieved or verified.",
        }

    original, src_status = await fetch_original_ephemeral(
        user_id=user_id,
        account_id=parse_uuid(acct["id"]),
        external_message_id=external_message_id,
    )
    if original is None:
        return {
            "available": False,
            "source_status": src_status,
            "external_message_id": external_message_id,
            "disclosure": f"Original message could not be retrieved (source_status={src_status}). Retained summaries are not verified exact wording.",
        }

    return {
        "available": True,
        "source_status": "available",
        "external_message_id": original.meta.external_message_id,
        "external_thread_id": original.meta.external_thread_id,
        "folder_role": original.meta.folder_role,
        "sender": original.meta.sender,
        "recipients": original.meta.recipients,
        "cc": original.meta.cc,
        "subject": original.meta.subject,
        "sent_at": original.meta.sent_at.isoformat() if original.meta.sent_at else None,
        "body_text": original.body_text,
        "body_source": original.body_source,
        "attachments": [
            {
                "filename": a.filename,
                "mime_type": a.mime_type,
                "size_bytes": a.size_bytes,
                "inspected": False,
            }
            for a in original.attachments
        ],
    }


# ---------------------------------------------------------------------------
# Phase 1B — Composition, Provider Drafts & Mandatory Send Approval Gate
# ---------------------------------------------------------------------------
@router.post("/drafts/compose")
async def compose_email_draft(
    body: EmailComposeRequest,
    user_id: str = Depends(_get_user_id),
):
    original_ctx = None
    mem_ctx = None
    if body.external_thread_id:
        detail = get_thread_memory_detail(user_id, body.external_thread_id)
        if detail:
            mem_ctx = json.dumps(
                {
                    "subject": detail["subject"],
                    "summary": detail["summary"],
                    "knowledge_records": detail.get("knowledge_records", [])[:10],
                }
            )
    if body.external_message_id:
        acct = _get_primary_account(user_id, include_disconnected=False)
        if acct:
            orig, _ = await fetch_original_ephemeral(
                user_id=user_id,
                account_id=parse_uuid(acct["id"]),
                external_message_id=body.external_message_id,
            )
            if orig:
                original_ctx = f"From: {orig.meta.sender}\nSubject: {orig.meta.subject}\n\n{orig.body_text}"

    draft = await compose_or_refine_email(
        instruction=body.instruction,
        action_type=body.action_type,
        tone=body.tone,
        recipient_context=body.recipient_context,
        current_draft=body.current_draft,
        current_subject=body.current_subject,
        original_context=original_ctx,
        email_memory_context=mem_ctx,
        refinement_mode=body.refinement_mode,
    )
    return {"draft": draft.model_dump()}


@router.post("/drafts/save")
async def save_provider_draft(
    body: EmailDraftSaveRequest,
    user_id: str = Depends(_get_user_id),
):
    acct = _get_active_account_or_404(user_id)
    if not acct.get("can_send"):
        raise HTTPException(
            status_code=403,
            detail="Connected account lacks compose scope. Reconnect Gmail with compose permission to save drafts.",
        )
    adapter = get_provider_adapter(acct["provider"])
    try:
        tokens = await load_and_refresh_tokens(parse_uuid(acct["id"]), adapter)
        saved = await adapter.save_draft(
            tokens,
            DraftRequest(
                to=body.to,
                cc=body.cc,
                bcc=body.bcc,
                subject=body.subject,
                body=body.body,
                external_thread_id=body.external_thread_id,
                in_reply_to=body.in_reply_to,
                provider_draft_id=body.provider_draft_id,
            ),
        )
    except Exception as exc:
        raise HTTPException(status_code=502, detail=sanitize_log_error(str(exc)))
    return {"saved": True, **saved}


_DEFINITIVE_4XX_RE = re.compile(r"\bHTTP\s+(400|401|403|404|413|422)\b")


def _error_response(
    status_code: int,
    *,
    code: str,
    message: str,
    action_status: Optional[str] = None,
) -> JSONResponse:
    """Return top-level structured error JSON compatible with string `detail` consumers."""
    payload: dict[str, Any] = {
        "detail": message,
        "code": code,
    }
    if action_status is not None:
        payload["status"] = action_status
    return JSONResponse(status_code=status_code, content=payload)


def _is_definitive_pre_send_error(exc: BaseException) -> bool:
    """Return True only when the provider definitively rejected the request before sending."""
    if isinstance(exc, (ProviderAccessRevokedError, ProviderNotFoundError, ProviderConfigError)):
        return True
    return bool(_DEFINITIVE_4XX_RE.search(str(exc)))


@router.get("/pending-actions")
async def list_pending_actions(
    status: str = Query(default="pending"),
    chat_thread_id: Optional[str] = Query(default=None),
    include_in_flight: bool = Query(default=True),
    user_id: str = Depends(_get_user_id),
):
    rows = list_pending_action_records(
        user_id,
        status=status,
        chat_thread_id=chat_thread_id.strip() if chat_thread_id and chat_thread_id.strip() else None,
        include_in_flight=include_in_flight,
        ascending=bool(chat_thread_id),
    )
    return {"pending_actions": rows, "count": len(rows)}


@router.post("/pending-actions", status_code=201)
async def stage_pending_send_action(
    body: StageSendRequest,
    user_id: str = Depends(_get_user_id),
):
    acct = _get_active_account_or_404(user_id)
    try:
        action = create_pending_action_record(
            user_id=user_id,
            account_id=parse_uuid(acct["id"]),
            action_type=body.action_type,
            to=body.to,
            cc=body.cc,
            bcc=body.bcc,
            subject=body.subject,
            body=body.body,
            external_thread_id=body.external_thread_id,
            in_reply_to=body.in_reply_to,
            provider_draft_id=body.provider_draft_id,
        )
    except PendingActionConflictError as exc:
        return _error_response(
            exc.http_status,
            code=exc.code,
            message=exc.message,
            action_status=exc.action_status,
        )
    return {"pending_action": action, "sent": False}


@router.post("/pending-actions/{action_id}/confirm")
async def confirm_and_send_action(
    action_id: str,
    body: ConfirmSendRequest,
    user_id: str = Depends(_get_user_id),
):
    if not body.confirmed:
        return _error_response(
            400,
            code="confirmation_required",
            message="Explicit user confirmation (`confirmed: true`) is required before sending any email.",
        )

    acct = _get_primary_account(user_id, include_disconnected=False)
    if acct is None:
        return _error_response(
            404,
            code="no_connected_account",
            message="No connected email account found.",
        )
    if not acct.get("can_send"):
        return _error_response(
            403,
            code="insufficient_gmail_scope",
            message="Connected account lacks compose scope. Reconnect Gmail with compose permission to send.",
        )

    try:
        claimed = claim_pending_action_for_send(
            user_id=user_id,
            action_id=action_id,
            fields_set=set(body.model_fields_set),
            to=body.to,
            cc=body.cc,
            bcc=body.bcc,
            subject=body.subject,
            body=body.body,
        )
    except PendingActionConflictError as exc:
        return _error_response(
            exc.http_status,
            code=exc.code,
            message=exc.message,
            action_status=exc.action_status,
        )

    adapter = get_provider_adapter(acct["provider"])
    try:
        tokens = await load_and_refresh_tokens(parse_uuid(acct["id"]), adapter)
        sent = await adapter.send_message(
            tokens,
            DraftRequest(
                to=claimed.to,
                cc=claimed.cc,
                bcc=claimed.bcc,
                subject=claimed.subject,
                body=claimed.body,
                external_thread_id=claimed.external_thread_id,
                in_reply_to=claimed.in_reply_to,
                provider_draft_id=claimed.provider_draft_id,
                client_message_id=claimed.client_message_id,
            ),
        )
    except Exception as exc:
        safe_err = sanitize_log_error(str(exc)) or type(exc).__name__
        if _is_definitive_pre_send_error(exc):
            updated = finalize_pending_action(
                user_id=user_id,
                action_id=claimed.id,
                new_status="failed",
                last_error=safe_err,
            )
            return _error_response(
                401 if isinstance(exc, ProviderAccessRevokedError) else 502,
                code="provider_rejected",
                message=f"Email could not be sent: {safe_err}",
                action_status=updated.get("status", "failed"),
            )
        updated = finalize_pending_action(
            user_id=user_id,
            action_id=claimed.id,
            new_status="send_unknown",
            last_error=safe_err,
        )
        return _error_response(
            502,
            code="action_send_unknown",
            message=(
                "Delivery could not be confirmed due to a network or server error. "
                "Please check Gmail Sent before retrying."
            ),
            action_status=updated.get("status", "send_unknown"),
        )

    try:
        out = finalize_pending_action(
            user_id=user_id,
            action_id=claimed.id,
            new_status="sent",
            sent_message_id=sent.get("external_message_id"),
        )
    except Exception as exc:
        logger.exception("Gmail send succeeded but DB finalize failed for action=%s", claimed.id)
        try:
            finalize_pending_action(
                user_id=user_id,
                action_id=claimed.id,
                new_status="send_unknown",
                sent_message_id=sent.get("external_message_id"),
                last_error=sanitize_log_error(str(exc)),
            )
        except Exception:
            logger.exception("Fallback transition to send_unknown failed for action=%s", claimed.id)
        return _error_response(
            500,
            code="action_send_unknown",
            message=(
                "Gmail reported the email was sent, but saving final status failed. "
                "Do not resend — check Gmail Sent and use Mark as Sent."
            ),
            action_status="send_unknown",
        )
    return {"sent": True, "pending_action": out, **sent}


@router.post("/pending-actions/{action_id}/cancel")
async def cancel_pending_action(action_id: str, user_id: str = Depends(_get_user_id)):
    try:
        out = cancel_pending_action_atomic(user_id=user_id, action_id=action_id)
    except PendingActionConflictError as exc:
        return _error_response(
            exc.http_status,
            code=exc.code,
            message=exc.message,
            action_status=exc.action_status,
        )
    return {"cancelled": True, "id": action_id, "pending_action": out}


@router.post("/pending-actions/{action_id}/mark-sent")
async def mark_pending_action_sent(action_id: str, user_id: str = Depends(_get_user_id)):
    """Manually reconcile a `send_unknown` action after the user confirms it in Gmail Sent."""
    try:
        out = mark_pending_action_sent_manual(user_id=user_id, action_id=action_id)
    except PendingActionConflictError as exc:
        return _error_response(
            exc.http_status,
            code=exc.code,
            message=exc.message,
            action_status=exc.action_status,
        )
    return {"sent": True, "pending_action": out}


# ---------------------------------------------------------------------------
# Phase 2 — Email Memory Management (Strictly Separate from /memories!)
# ---------------------------------------------------------------------------
@router.get("/memory/threads")
async def get_email_memory_threads(
    q: Optional[str] = Query(default=None),
    limit: int = Query(default=50, ge=1, le=200),
    user_id: str = Depends(_get_user_id),
):
    threads = list_thread_memories(user_id, limit=limit, query=q)
    return {"threads": threads, "count": len(threads)}


@router.get("/memory/threads/{external_thread_id}")
async def get_email_memory_thread(
    external_thread_id: str,
    user_id: str = Depends(_get_user_id),
):
    detail = get_thread_memory_detail(user_id, external_thread_id)
    if detail is None:
        raise HTTPException(status_code=404, detail="Email thread memory not found.")
    return {"thread": detail}


@router.patch("/memory/records/{record_id}")
async def patch_email_knowledge_record(
    record_id: str,
    body: KnowledgeUpdateRequest,
    user_id: str = Depends(_get_user_id),
):
    try:
        updated = update_knowledge_record(
            user_id,
            record_id,
            summary=body.summary,
            record_status=body.record_status,
            certainty=body.certainty,
        )
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc))
    if updated is None:
        raise HTTPException(status_code=404, detail="Email knowledge record not found.")
    return {"record": updated}


@router.delete("/memory/records/{record_id}")
async def delete_email_knowledge_record_endpoint(
    record_id: str,
    user_id: str = Depends(_get_user_id),
):
    if not delete_knowledge_record(user_id, record_id):
        raise HTTPException(status_code=404, detail="Email knowledge record not found.")
    return {"deleted": True, "id": record_id, "tasks_affected": False}


@router.delete("/memory/threads/{thread_memory_id}")
async def delete_email_thread_memory_endpoint(
    thread_memory_id: str,
    user_id: str = Depends(_get_user_id),
):
    if not delete_thread_memory(user_id, thread_memory_id):
        raise HTTPException(status_code=404, detail="Email thread memory not found.")
    return {"deleted": True, "id": thread_memory_id, "tasks_affected": False}


@router.delete("/memory")
async def clear_email_memory_endpoint(user_id: str = Depends(_get_user_id)):
    counts = clear_all_email_memory(user_id)
    return {"cleared": True, **counts, "personal_memory_affected": False, "tasks_affected": False}


@router.post("/memory/prune")
async def prune_email_memory_endpoint(
    body: PruneMemoryRequest,
    user_id: str = Depends(_get_user_id),
):
    deleted_threads = prune_email_memory(user_id, older_than_days=body.older_than_days)
    return {"pruned_threads": deleted_threads, "older_than_days": body.older_than_days}


# ---------------------------------------------------------------------------
# Phase 3 — In-App Notifications, Missed-Important Review & Follow-Ups
# ---------------------------------------------------------------------------
@router.get("/notifications")
async def list_email_notifications(
    unread_only: bool = Query(default=False),
    limit: int = Query(default=50, ge=1, le=200),
    user_id: str = Depends(_get_user_id),
):
    with get_db_session() as session:
        q = session.query(EmailNotification).filter(
            EmailNotification.user_id == user_id,
            EmailNotification.is_dismissed.is_(False),
        )
        if unread_only:
            q = q.filter(EmailNotification.is_read.is_(False))
        rows = q.order_by(EmailNotification.created_at.desc()).limit(limit).all()
        return {"notifications": [r.to_dict() for r in rows], "count": len(rows)}


@router.get("/missed-important")
async def get_missed_important_review(user_id: str = Depends(_get_user_id)):
    with get_db_session() as session:
        rows = (
            session.query(EmailNotification)
            .filter(
                EmailNotification.user_id == user_id,
                EmailNotification.is_read.is_(False),
                EmailNotification.is_dismissed.is_(False),
            )
            .order_by(EmailNotification.created_at.desc())
            .limit(50)
            .all()
        )
        return {"items": [r.to_dict() for r in rows], "count": len(rows)}


@router.patch("/notifications/{notification_id}/read")
async def mark_notification_read(notification_id: str, user_id: str = Depends(_get_user_id)):
    uid = parse_uuid(notification_id)
    if uid is None:
        raise HTTPException(status_code=400, detail="Invalid notification ID.")
    with get_db_session() as session:
        row = (
            session.query(EmailNotification)
            .filter(EmailNotification.id == uid, EmailNotification.user_id == user_id)
            .first()
        )
        if row is None:
            raise HTTPException(status_code=404, detail="Notification not found.")
        row.is_read = True
        return {"notification": row.to_dict()}


@router.post("/notifications/mark-all-read")
async def mark_all_notifications_read(user_id: str = Depends(_get_user_id)):
    with get_db_session() as session:
        count = (
            session.query(EmailNotification)
            .filter(EmailNotification.user_id == user_id, EmailNotification.is_read.is_(False))
            .update({EmailNotification.is_read: True}, synchronize_session=False)
        )
        return {"marked_read": count}


@router.get("/follow-ups")
async def list_email_followups_endpoint(
    status: Optional[str] = Query(default=None),
    direction: Optional[str] = Query(default=None),
    user_id: str = Depends(_get_user_id),
):
    items = list_follow_ups(user_id, status=status, direction=direction)
    return {"follow_ups": items, "count": len(items)}


@router.patch("/follow-ups/{follow_up_id}")
async def patch_email_followup(
    follow_up_id: str,
    body: FollowUpUpdateRequest,
    user_id: str = Depends(_get_user_id),
):
    try:
        updated = update_follow_up_status(user_id, follow_up_id, body.status, note=body.note)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc))
    if updated is None:
        raise HTTPException(status_code=404, detail="Follow-up not found.")
    return {"follow_up": updated}


@router.post("/follow-ups/{follow_up_id}/promote")
async def promote_followup_endpoint(
    follow_up_id: str,
    body: PromoteFollowUpRequest,
    user_id: str = Depends(_get_user_id),
):
    try:
        res = promote_follow_up_to_task(
            user_id,
            follow_up_id,
            title=body.title,
            due_date=body.due_date,
            priority=body.priority,
        )
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc))
    if res is None:
        raise HTTPException(status_code=404, detail="Follow-up not found.")
    return res


# ---------------------------------------------------------------------------
# Phase 4A — Task Proposals (Strict Human Approval Gate)
# ---------------------------------------------------------------------------
@router.get("/task-proposals")
async def list_email_task_proposals_endpoint(
    status: str = Query(default="pending"),
    user_id: str = Depends(_get_user_id),
):
    items = list_task_proposals(user_id, status=status)
    return {"proposals": items, "count": len(items)}


@router.post("/task-proposals/{proposal_id}/approve")
async def approve_email_task_proposal(
    proposal_id: str,
    body: ApproveProposalRequest,
    user_id: str = Depends(_get_user_id),
):
    try:
        res = approve_task_proposal(
            user_id,
            proposal_id,
            title=body.title,
            description=body.description,
            due_date=body.due_date,
            due_time=body.due_time,
            priority=body.priority,
        )
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc))
    if res is None:
        raise HTTPException(status_code=404, detail="Task proposal not found.")
    return res


@router.post("/task-proposals/{proposal_id}/dismiss")
async def dismiss_email_task_proposal(
    proposal_id: str,
    user_id: str = Depends(_get_user_id),
):
    try:
        res = dismiss_task_proposal(user_id, proposal_id)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc))
    if res is None:
        raise HTTPException(status_code=404, detail="Task proposal not found.")
    return {"proposal": res}


# ---------------------------------------------------------------------------
# Phase 4B — Recurring Contact Context & Inferred Cross-Thread Links
# ---------------------------------------------------------------------------
@router.get("/contacts")
async def list_email_contacts_endpoint(
    limit: int = Query(default=100, ge=1, le=200),
    user_id: str = Depends(_get_user_id),
):
    items = list_contacts(user_id, limit=limit)
    return {"contacts": items, "count": len(items)}


@router.patch("/contacts/{contact_id}")
async def patch_email_contact_endpoint(
    contact_id: str,
    body: ContactUpdateRequest,
    user_id: str = Depends(_get_user_id),
):
    try:
        updated = update_contact(
            user_id,
            contact_id,
            display_name=body.display_name,
            organization=body.organization,
            role=body.role,
            context_summary=body.context_summary,
        )
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc))
    if updated is None:
        raise HTTPException(status_code=404, detail="Contact context not found.")
    return {"contact": updated}


@router.get("/thread-links")
async def list_email_thread_links_endpoint(
    include_dismissed: bool = Query(default=False),
    user_id: str = Depends(_get_user_id),
):
    items = list_cross_thread_links(user_id, include_dismissed=include_dismissed)
    return {"links": items, "count": len(items)}


@router.patch("/thread-links/{link_id}")
async def patch_email_thread_link_endpoint(
    link_id: str,
    body: ThreadLinkUpdateRequest,
    user_id: str = Depends(_get_user_id),
):
    try:
        updated = update_cross_thread_link(user_id, link_id, status=body.status)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc))
    if updated is None:
        raise HTTPException(status_code=404, detail="Cross-thread link not found.")
    return {"link": updated}
