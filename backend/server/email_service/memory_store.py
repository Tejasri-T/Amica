"""
Amica — Email Memory Store, Follow-Ups, Task Proposals & Cross-Layer Rules
Implements:
- Level A conversation-level memory (updated in place, bounded).
- Level B individual knowledge records with orthogonal `record_status`,
  `source_status`, and `certainty`, plus contradiction/superseding history.
- Scoped Sent-mail follow-up resolution (`waiting_for_user` vs `waiting_for_other`).
- User-approved task proposals integrated into Amica's existing `tasks` table
  (`tags=["email"]` + `source_*` references) with independent lifecycle!
- Cross-layer deletion protection (deleting Email Memory, deleting provider mail,
  or disconnecting NEVER auto-deletes approved Amica tasks).
- Phase 4B recurring contact context & inferred cross-thread links.
- Retention/pruning helpers.
Strictly isolated from `user_memories` (Personal Memory).
"""

from __future__ import annotations

import hashlib
import json
import re
from datetime import date, datetime, timedelta
from typing import Any, Optional

from sqlalchemy import and_, or_

from database import (
    Task,
    TaskStatus,
    complete_task_record,
    create_task_record,
    get_db_session,
    parse_uuid,
    update_task_record,
    utcnow,
)

from .analyzer import EmailAnalysisOutput
from .models import (
    ALLOWED_CERTAINTY_LEVELS,
    ALLOWED_EMAIL_SOURCE_STATUSES,
    ALLOWED_FOLLOW_UP_STATUSES,
    ALLOWED_RECORD_STATUSES,
    EmailAccount,
    EmailContactContext,
    EmailCrossThreadLink,
    EmailFollowUp,
    EmailKnowledgeRecord,
    EmailMessageMeta,
    EmailNotification,
    EmailTaskProposal,
    EmailThreadMemory,
)
from .provider import NormalizedMessageMeta


def _norm_topic(raw: str, fallback: str = "general") -> str:
    cleaned = re.sub(r"[^a-z0-9]+", "_", (raw or "").strip().lower()).strip("_")
    return cleaned[:100] or fallback


def _dedup_list(existing: list[str], additions: list[str], max_items: int = 100) -> list[str]:
    out = list(existing or [])
    seen = set(out)
    for item in additions or []:
        s = str(item or "").strip()
        if s and s not in seen:
            seen.add(s)
            out.append(s)
    return out[-max_items:]


def _load_json_list(raw: Optional[str]) -> list[str]:
    if not raw:
        return []
    try:
        parsed = json.loads(raw)
        return [str(x) for x in parsed] if isinstance(parsed, list) else []
    except Exception:
        return []


def _extract_email_address(sender: str) -> tuple[str, Optional[str]]:
    match = re.search(r"^(.*?)\s*<([^>]+)>$", (sender or "").strip())
    if match:
        name = match.group(1).strip().strip('"') or None
        return match.group(2).strip().lower(), name
    return (sender or "").strip().lower(), None


def _make_proposal_dedup_key(
    source_account_id: str,
    external_thread_id: str,
    topic_key: str,
    proposal_kind: str,
    extra: str = "",
) -> str:
    payload = f"{source_account_id}|{external_thread_id}|{topic_key}|{proposal_kind}|{extra}"
    return hashlib.sha256(payload.encode("utf-8")).hexdigest()[:64]


# ---------------------------------------------------------------------------
# Persist Analysis Results (Level A + Level B + Follow-Ups + Proposals + 4B)
# ---------------------------------------------------------------------------
def persist_analysis_results(
    *,
    user_id: str,
    account_id: Any,
    meta: NormalizedMessageMeta,
    analysis: EmailAnalysisOutput,
    default_timezone: str = "Asia/Kolkata",
) -> dict[str, Any]:
    """
    Atomically write derived Email Memory updates without storing raw body or snippet.
    Preserves unrelated Level B items on multi-topic threads and marks superseded records.
    """
    source_account_id = str(account_id)
    now = utcnow()
    is_sent = (meta.folder_role or "").lower() == "sent"
    created_knowledge = 0
    superseded_knowledge = 0
    resolved_followups = 0
    created_proposals = 0

    with get_db_session() as session:
        # 1. Update EmailMessageMeta classification fields
        meta_row = (
            session.query(EmailMessageMeta)
            .filter(
                EmailMessageMeta.account_id == account_id,
                EmailMessageMeta.external_message_id == meta.external_message_id,
            )
            .first()
        )
        if meta_row is not None:
            meta_row.categories_json = json.dumps(list(analysis.categories or []))
            meta_row.intent = (analysis.intent or "")[:80]
            meta_row.response_needed = bool(analysis.response_needed)
            meta_row.urgency_level = analysis.urgency_level or "none"
            meta_row.processing_state = "processed"
            meta_row.source_status = "available"
            meta_row.last_error = None
            meta_row.updated_at = now

        # 2. Level A — Upsert rolling conversation-level summary in place (bounded)
        thread_mem = (
            session.query(EmailThreadMemory)
            .filter(
                EmailThreadMemory.user_id == user_id,
                EmailThreadMemory.provider == meta.provider,
                EmailThreadMemory.source_account_id == source_account_id,
                EmailThreadMemory.external_thread_id == meta.external_thread_id,
            )
            .first()
        )
        if thread_mem is None:
            thread_mem = EmailThreadMemory(
                user_id=user_id,
                account_id=account_id,
                provider=meta.provider,
                source_account_id=source_account_id,
                external_thread_id=meta.external_thread_id,
                subject=(meta.subject or "")[:512],
                message_ids_json=json.dumps([meta.external_message_id]),
                summary=(analysis.thread_summary or meta.subject or "")[:1500],
                purpose=(analysis.thread_purpose or "")[:120] or None,
                thread_status=(analysis.thread_status or "active")[:40],
                expected_responder=(analysis.expected_responder or "")[:120] or None,
                categories_json=json.dumps(list(analysis.categories or [])),
                source_status="available",
                last_message_at=meta.sent_at or now,
                created_at=now,
                updated_at=now,
            )
            session.add(thread_mem)
            session.flush()
        else:
            msg_ids = _load_json_list(thread_mem.message_ids_json)
            thread_mem.message_ids_json = json.dumps(_dedup_list(msg_ids, [meta.external_message_id]))
            if analysis.thread_summary:
                thread_mem.summary = analysis.thread_summary[:1500]
            if analysis.thread_purpose:
                thread_mem.purpose = analysis.thread_purpose[:120]
            if analysis.thread_status:
                thread_mem.thread_status = analysis.thread_status[:40]
            thread_mem.expected_responder = (analysis.expected_responder or "")[:120] or thread_mem.expected_responder
            merged_cats = _dedup_list(_load_json_list(thread_mem.categories_json), list(analysis.categories or []), 10)
            thread_mem.categories_json = json.dumps(merged_cats)
            thread_mem.source_status = "available"
            if meta.sent_at and (thread_mem.last_message_at is None or meta.sent_at >= thread_mem.last_message_at):
                thread_mem.last_message_at = meta.sent_at
            thread_mem.updated_at = now

        # 3. Level B — Individual knowledge records with superseding & multi-topic isolation
        for item in analysis.knowledge_items or []:
            topic_key = _norm_topic(item.topic_key, fallback="detail")
            summary_text = (item.summary or "").strip()[:1000]
            if not summary_text:
                continue

            existing_current = (
                session.query(EmailKnowledgeRecord)
                .filter(
                    EmailKnowledgeRecord.thread_memory_id == thread_mem.id,
                    EmailKnowledgeRecord.topic_key == topic_key,
                    EmailKnowledgeRecord.record_status == "current",
                )
                .all()
            )

            # Deduplicate exact repeat on same topic
            exact_match = next(
                (r for r in existing_current if r.summary.strip().lower() == summary_text.lower()),
                None,
            )
            if exact_match is not None:
                mids = _load_json_list(exact_match.external_message_ids_json)
                exact_match.external_message_ids_json = json.dumps(_dedup_list(mids, [meta.external_message_id]))
                if item.certainty in ALLOWED_CERTAINTY_LEVELS:
                    exact_match.certainty = item.certainty
                exact_match.updated_at = now
                continue

            # Create new Level B record
            new_rec = EmailKnowledgeRecord(
                user_id=user_id,
                thread_memory_id=thread_mem.id,
                provider=meta.provider,
                source_account_id=source_account_id,
                external_thread_id=meta.external_thread_id,
                external_message_ids_json=json.dumps([meta.external_message_id]),
                record_type=item.record_type,
                topic_key=topic_key,
                summary=summary_text,
                owner=item.owner,
                due_date_text=(item.due_date_text or "")[:120] or None,
                due_at_iso=(item.due_at_iso or "")[:80] or None,
                timezone_ambiguous=bool(item.timezone_ambiguous),
                record_status="current",
                source_status="available",
                certainty=item.certainty if item.certainty in ALLOWED_CERTAINTY_LEVELS else "inferred",
                extraction_timestamp=now,
                created_at=now,
                updated_at=now,
            )
            session.add(new_rec)
            session.flush()
            created_knowledge += 1

            # Mark prior records on the SAME topic_key as superseded ONLY (other topics untouched!)
            if existing_current and (item.supersedes_topic or item.due_at_iso or item.record_type in ("change", "deadline", "decision")):
                for old_rec in existing_current:
                    old_rec.record_status = "superseded"
                    old_rec.superseded_by_id = new_rec.id
                    old_rec.updated_at = now
                    superseded_knowledge += 1

        # 4. Follow-ups (Phase 3) — Scoped Sent-mail resolution!
        if is_sent and analysis.resolved_follow_up_topics:
            open_fus = (
                session.query(EmailFollowUp)
                .filter(
                    EmailFollowUp.user_id == user_id,
                    EmailFollowUp.source_account_id == source_account_id,
                    EmailFollowUp.external_thread_id == meta.external_thread_id,
                    EmailFollowUp.direction == "waiting_for_user",
                    EmailFollowUp.status == "open",
                )
                .all()
            )
            resolved_norm = {_norm_topic(t) for t in analysis.resolved_follow_up_topics if t}
            for fu in open_fus:
                fu_topic = _norm_topic(fu.topic_key)
                if fu_topic in resolved_norm or (
                    "general_reply" in resolved_norm and fu_topic == "general_reply"
                ):
                    fu.status = "resolved"
                    fu.resolved_by_message_id = meta.external_message_id
                    fu.resolution_note = "Resolved by outgoing Sent reply."
                    fu.updated_at = now
                    resolved_followups += 1
            # NOTE: unrelated waiting_for_user items AND all waiting_for_other items are PRESERVED!

        sender_email, _ = _extract_email_address(meta.sender)
        for fu_item in analysis.follow_ups or []:
            topic_key = _norm_topic(fu_item.topic_key, fallback="general_reply")
            existing_fu = (
                session.query(EmailFollowUp)
                .filter(
                    EmailFollowUp.user_id == user_id,
                    EmailFollowUp.source_account_id == source_account_id,
                    EmailFollowUp.external_thread_id == meta.external_thread_id,
                    EmailFollowUp.topic_key == topic_key,
                    EmailFollowUp.direction == fu_item.direction,
                    EmailFollowUp.status == "open",
                )
                .first()
            )
            parsed_fu_date: Optional[date] = None
            if fu_item.follow_up_date:
                try:
                    parsed_fu_date = datetime.strptime(fu_item.follow_up_date, "%Y-%m-%d").date()
                except ValueError:
                    parsed_fu_date = None

            if existing_fu is not None:
                mids = _load_json_list(existing_fu.source_message_ids_json)
                existing_fu.source_message_ids_json = json.dumps(_dedup_list(mids, [meta.external_message_id]))
                existing_fu.last_sender = sender_email or existing_fu.last_sender
                if parsed_fu_date:
                    existing_fu.follow_up_date = parsed_fu_date
                    existing_fu.date_certainty = fu_item.date_certainty
                existing_fu.updated_at = now
            else:
                counterparty = (
                    (meta.recipients[0] if meta.recipients else "")
                    if is_sent
                    else (sender_email or meta.sender)
                )
                session.add(
                    EmailFollowUp(
                        user_id=user_id,
                        provider=meta.provider,
                        source_account_id=source_account_id,
                        external_thread_id=meta.external_thread_id,
                        source_message_ids_json=json.dumps([meta.external_message_id]),
                        topic_key=topic_key,
                        direction=fu_item.direction,
                        counterparty=counterparty[:255] if counterparty else None,
                        expected_responder=(fu_item.expected_responder or "")[:255] or (
                            "user" if fu_item.direction == "waiting_for_user" else counterparty[:255]
                        ),
                        last_sender=sender_email[:255] if sender_email else None,
                        reason=(fu_item.reason or "Response expected.")[:600],
                        follow_up_date=parsed_fu_date,
                        date_certainty=fu_item.date_certainty,
                        status="open",
                        source_status="available",
                        created_at=now,
                        updated_at=now,
                    )
                )

        # 5. Task Proposals (Phase 4A) — NEVER auto-create tasks!
        existing_tasks = (
            session.query(Task)
            .filter(
                Task.source_type == "email",
                Task.source_account_id == source_account_id,
                Task.source_thread_id == meta.external_thread_id,
            )
            .all()
        )
        for prop in analysis.action_proposals or []:
            topic_key = _norm_topic(prop.topic_key, fallback="action")
            # Match any existing approved task in this thread
            matched_task = None
            for t in existing_tasks:
                if prop.title.lower()[:25] in (t.title or "").lower() or (t.title or "").lower()[:25] in prop.title.lower():
                    matched_task = t
                    break
            if matched_task is None and len(existing_tasks) == 1 and prop.proposal_kind in ("update_deadline", "cancel_or_complete"):
                matched_task = existing_tasks[0]

            # Never recreate an already completed task
            if matched_task is not None and matched_task.status == TaskStatus.completed and prop.proposal_kind == "create":
                continue

            kind = prop.proposal_kind
            target_task_id = matched_task.id if matched_task is not None else None
            if matched_task is not None and kind == "create":
                # If due date changed, propose update instead of duplicate create
                existing_due = matched_task.due_date.isoformat() if matched_task.due_date else None
                if prop.proposed_due_date and prop.proposed_due_date != existing_due:
                    kind = "update_deadline"
                else:
                    # Exact duplicate task already exists — just attach source_message_id reference
                    matched_task.source_message_id = meta.external_message_id
                    matched_task.source_status = "available"
                    continue

            dedup_extra = prop.proposed_due_date or "" if kind == "update_deadline" else ""
            dedup_key = _make_proposal_dedup_key(
                source_account_id,
                meta.external_thread_id,
                topic_key,
                kind,
                extra=dedup_extra,
            )
            existing_prop = (
                session.query(EmailTaskProposal)
                .filter(
                    EmailTaskProposal.user_id == user_id,
                    EmailTaskProposal.dedup_key == dedup_key,
                )
                .first()
            )
            if existing_prop is not None:
                # Respect dismissed items & prevent duplicates; just append supporting message ID
                mids = _load_json_list(existing_prop.source_message_ids_json)
                existing_prop.source_message_ids_json = json.dumps(_dedup_list(mids, [meta.external_message_id]))
                existing_prop.updated_at = now
                continue

            session.add(
                EmailTaskProposal(
                    user_id=user_id,
                    provider=meta.provider,
                    source_account_id=source_account_id,
                    external_thread_id=meta.external_thread_id,
                    source_message_ids_json=json.dumps([meta.external_message_id]),
                    target_task_id=target_task_id,
                    proposal_kind=kind,
                    topic_key=topic_key,
                    title=(prop.title or "Email action")[:255],
                    description=(prop.description or "")[:1000] or None,
                    proposed_due_date=prop.proposed_due_date,
                    proposed_due_time=prop.proposed_due_time,
                    proposed_timezone=prop.proposed_timezone or default_timezone,
                    due_date_text=(prop.due_date_text or "")[:120] or None,
                    timezone_ambiguous=bool(prop.timezone_ambiguous),
                    priority=prop.priority if prop.priority in ("low", "medium", "high") else "medium",
                    certainty=prop.certainty if prop.certainty in ALLOWED_CERTAINTY_LEVELS else "requested",
                    owner=prop.owner,
                    status="pending",
                    dedup_key=dedup_key,
                    created_at=now,
                    updated_at=now,
                )
            )
            created_proposals += 1

        # 6. Phase 4B — Lightweight recurring contact context
        if not is_sent and sender_email and "@" in sender_email:
            _, sender_name = _extract_email_address(meta.sender)
            contact = (
                session.query(EmailContactContext)
                .filter(
                    EmailContactContext.user_id == user_id,
                    EmailContactContext.email_address == sender_email,
                )
                .first()
            )
            if contact is None:
                session.add(
                    EmailContactContext(
                        user_id=user_id,
                        email_address=sender_email,
                        display_name=sender_name,
                        organization=analysis.contact_organization,
                        role=analysis.contact_role,
                        context_summary=(analysis.thread_purpose or meta.subject or "")[:400] or None,
                        thread_ids_json=json.dumps([meta.external_thread_id]),
                        interaction_count=1,
                        last_interaction_at=meta.sent_at or now,
                        created_at=now,
                        updated_at=now,
                    )
                )
            else:
                tids = _load_json_list(contact.thread_ids_json)
                contact.thread_ids_json = json.dumps(_dedup_list(tids, [meta.external_thread_id], 50))
                contact.interaction_count = int(contact.interaction_count or 0) + 1
                if not contact.user_corrected:
                    if sender_name and not contact.display_name:
                        contact.display_name = sender_name
                    if analysis.contact_organization and not contact.organization:
                        contact.organization = analysis.contact_organization
                    if analysis.contact_role and not contact.role:
                        contact.role = analysis.contact_role
                contact.last_interaction_at = meta.sent_at or now
                contact.updated_at = now

    return {
        "created_knowledge": created_knowledge,
        "superseded_knowledge": superseded_knowledge,
        "resolved_followups": resolved_followups,
        "created_proposals": created_proposals,
    }


# ---------------------------------------------------------------------------
# Query, Edit, Delete, Prune & Cross-Layer Source Status Propagation
# ---------------------------------------------------------------------------
def list_thread_memories(
    user_id: str,
    *,
    limit: int = 50,
    query: Optional[str] = None,
) -> list[dict[str, Any]]:
    """List Level A threads with their Level B items (strictly separate from Personal Memory)."""
    with get_db_session() as session:
        q = session.query(EmailThreadMemory).filter(EmailThreadMemory.user_id == user_id)
        if query and query.strip():
            like_pat = f"%{query.strip()}%"
            q = q.filter(
                or_(
                    EmailThreadMemory.subject.ilike(like_pat),
                    EmailThreadMemory.summary.ilike(like_pat),
                    EmailThreadMemory.purpose.ilike(like_pat),
                )
            )
        threads = q.order_by(EmailThreadMemory.updated_at.desc()).limit(max(1, min(200, limit))).all()
        thread_ids = [t.id for t in threads]
        records_by_thread: dict[Any, list[dict[str, Any]]] = {}
        if thread_ids:
            recs = (
                session.query(EmailKnowledgeRecord)
                .filter(EmailKnowledgeRecord.thread_memory_id.in_(thread_ids))
                .order_by(EmailKnowledgeRecord.updated_at.desc())
                .all()
            )
            for r in recs:
                records_by_thread.setdefault(r.thread_memory_id, []).append(r.to_dict())

        results: list[dict[str, Any]] = []
        for t in threads:
            d = t.to_dict()
            d["knowledge_records"] = records_by_thread.get(t.id, [])
            results.append(d)
        return results


def get_thread_memory_detail(user_id: str, external_thread_id: str) -> Optional[dict[str, Any]]:
    with get_db_session() as session:
        t = (
            session.query(EmailThreadMemory)
            .filter(
                EmailThreadMemory.user_id == user_id,
                EmailThreadMemory.external_thread_id == external_thread_id,
            )
            .order_by(EmailThreadMemory.updated_at.desc())
            .first()
        )
        if t is None:
            return None
        recs = (
            session.query(EmailKnowledgeRecord)
            .filter(EmailKnowledgeRecord.thread_memory_id == t.id)
            .order_by(EmailKnowledgeRecord.updated_at.desc())
            .all()
        )
        d = t.to_dict()
        d["knowledge_records"] = [r.to_dict() for r in recs]
        return d


def update_knowledge_record(
    user_id: str,
    record_id: str,
    *,
    summary: Optional[str] = None,
    record_status: Optional[str] = None,
    certainty: Optional[str] = None,
) -> Optional[dict[str, Any]]:
    uid = parse_uuid(record_id)
    if uid is None:
        raise ValueError("Invalid knowledge record ID")
    if record_status is not None and record_status not in ALLOWED_RECORD_STATUSES:
        raise ValueError(f"Invalid record_status '{record_status}'")
    if certainty is not None and certainty not in ALLOWED_CERTAINTY_LEVELS:
        raise ValueError(f"Invalid certainty '{certainty}'")

    with get_db_session() as session:
        rec = (
            session.query(EmailKnowledgeRecord)
            .filter(EmailKnowledgeRecord.id == uid, EmailKnowledgeRecord.user_id == user_id)
            .first()
        )
        if rec is None:
            return None
        if summary is not None:
            rec.summary = summary.strip()[:1000]
        if record_status is not None:
            rec.record_status = record_status
        if certainty is not None:
            rec.certainty = certainty
        rec.updated_at = utcnow()
        session.flush()
        return rec.to_dict()


def delete_knowledge_record(user_id: str, record_id: str) -> bool:
    """Delete a single Level B record. NEVER deletes approved Amica tasks."""
    uid = parse_uuid(record_id)
    if uid is None:
        return False
    with get_db_session() as session:
        rec = (
            session.query(EmailKnowledgeRecord)
            .filter(EmailKnowledgeRecord.id == uid, EmailKnowledgeRecord.user_id == user_id)
            .first()
        )
        if rec is None:
            return False
        session.delete(rec)
        return True


def delete_thread_memory(user_id: str, thread_memory_id: str) -> bool:
    """Delete a Level A thread memory (+ its Level B items). NEVER deletes approved Amica tasks."""
    uid = parse_uuid(thread_memory_id)
    if uid is None:
        return False
    with get_db_session() as session:
        t = (
            session.query(EmailThreadMemory)
            .filter(EmailThreadMemory.id == uid, EmailThreadMemory.user_id == user_id)
            .first()
        )
        if t is None:
            return False
        session.delete(t)
        return True


def clear_all_email_memory(user_id: str) -> dict[str, int]:
    """
    Clear all Email Memory (Level A, Level B, follow-ups, contacts, cross-thread links,
    notifications). NEVER deletes approved Amica tasks or Personal Memory (`user_memories`)!
    """
    with get_db_session() as session:
        n_threads = session.query(EmailThreadMemory).filter(EmailThreadMemory.user_id == user_id).delete()
        n_followups = session.query(EmailFollowUp).filter(EmailFollowUp.user_id == user_id).delete()
        n_contacts = session.query(EmailContactContext).filter(EmailContactContext.user_id == user_id).delete()
        n_links = session.query(EmailCrossThreadLink).filter(EmailCrossThreadLink.user_id == user_id).delete()
        n_notifs = session.query(EmailNotification).filter(EmailNotification.user_id == user_id).delete()
        return {
            "deleted_threads": n_threads,
            "deleted_followups": n_followups,
            "deleted_contacts": n_contacts,
            "deleted_links": n_links,
            "deleted_notifications": n_notifs,
        }


def prune_email_memory(user_id: str, *, older_than_days: int = 90) -> int:
    """Bounded retention pruning for stale Email Memory threads (never touches Tasks!)."""
    cutoff = utcnow() - timedelta(days=max(7, int(older_than_days)))
    with get_db_session() as session:
        deleted = (
            session.query(EmailThreadMemory)
            .filter(
                EmailThreadMemory.user_id == user_id,
                EmailThreadMemory.updated_at < cutoff,
            )
            .delete()
        )
        return deleted


def mark_source_status_for_message(
    user_id: str,
    source_account_id: str,
    external_message_id: str,
    source_status: str,
) -> None:
    """
    Update orthogonal `source_status` WITHOUT overwriting `record_status` or
    deleting any derived Email Memory records or approved Amica tasks!
    """
    if source_status not in ALLOWED_EMAIL_SOURCE_STATUSES:
        return
    with get_db_session() as session:
        # 1. Message metadata
        meta = (
            session.query(EmailMessageMeta)
            .filter(
                EmailMessageMeta.user_id == user_id,
                EmailMessageMeta.external_message_id == external_message_id,
            )
            .first()
        )
        if meta is not None:
            meta.source_status = source_status

        # 2. Level B knowledge records referencing this message
        recs = (
            session.query(EmailKnowledgeRecord)
            .filter(
                EmailKnowledgeRecord.user_id == user_id,
                EmailKnowledgeRecord.source_account_id == source_account_id,
            )
            .all()
        )
        affected_thread_ids: set[Any] = set()
        for rec in recs:
            mids = _load_json_list(rec.external_message_ids_json)
            if external_message_id in mids:
                rec.source_status = source_status
                affected_thread_ids.add(rec.thread_memory_id)

        if affected_thread_ids:
            threads = (
                session.query(EmailThreadMemory)
                .filter(EmailThreadMemory.id.in_(affected_thread_ids))
                .all()
            )
            for t in threads:
                t.source_status = source_status

        # 3. Follow-ups referencing this message
        fus = (
            session.query(EmailFollowUp)
            .filter(
                EmailFollowUp.user_id == user_id,
                EmailFollowUp.source_account_id == source_account_id,
            )
            .all()
        )
        for fu in fus:
            if external_message_id in _load_json_list(fu.source_message_ids_json):
                fu.source_status = source_status

        # 4. Existing approved tasks — NEVER deleted; source_status updated only
        tasks = (
            session.query(Task)
            .filter(
                Task.source_type == "email",
                Task.source_account_id == source_account_id,
                Task.source_message_id == external_message_id,
            )
            .all()
        )
        for task in tasks:
            task.source_status = source_status


def mark_account_disconnected(
    user_id: str,
    account_id: Any,
    *,
    retain_memory: bool = True,
) -> dict[str, Any]:
    """
    Disconnect an email account per v2.1 cross-layer deletion rules:
    - Stops monitoring immediately and wipes encrypted tokens.
    - Marks previously approved `email`-tagged Amica tasks as `source_status='access_revoked'` (NEVER deleted).
    - Either retains Email Memory marked `source_status='access_revoked'` OR deletes it per user choice.
    """
    source_account_id = str(account_id)
    now = utcnow()
    with get_db_session() as session:
        acct = (
            session.query(EmailAccount)
            .filter(EmailAccount.id == account_id, EmailAccount.user_id == user_id)
            .first()
        )
        if acct is None:
            return {"disconnected": False}

        acct.status = "disconnected"
        acct.encrypted_tokens = None
        acct.monitoring_paused = True
        acct.next_check_at = None
        acct.updated_at = now

        # Approved tasks survive disconnect — only source_status updated
        updated_tasks = (
            session.query(Task)
            .filter(Task.source_type == "email", Task.source_account_id == source_account_id)
            .update({Task.source_status: "access_revoked"}, synchronize_session=False)
        )

        if retain_memory:
            session.query(EmailThreadMemory).filter(
                EmailThreadMemory.user_id == user_id,
                EmailThreadMemory.source_account_id == source_account_id,
            ).update({EmailThreadMemory.source_status: "access_revoked"}, synchronize_session=False)
            session.query(EmailKnowledgeRecord).filter(
                EmailKnowledgeRecord.user_id == user_id,
                EmailKnowledgeRecord.source_account_id == source_account_id,
            ).update({EmailKnowledgeRecord.source_status: "access_revoked"}, synchronize_session=False)
            session.query(EmailFollowUp).filter(
                EmailFollowUp.user_id == user_id,
                EmailFollowUp.source_account_id == source_account_id,
            ).update({EmailFollowUp.source_status: "access_revoked"}, synchronize_session=False)
            memory_action = "retained_as_access_revoked"
        else:
            session.query(EmailThreadMemory).filter(
                EmailThreadMemory.user_id == user_id,
                EmailThreadMemory.source_account_id == source_account_id,
            ).delete(synchronize_session=False)
            session.query(EmailFollowUp).filter(
                EmailFollowUp.user_id == user_id,
                EmailFollowUp.source_account_id == source_account_id,
            ).delete(synchronize_session=False)
            session.query(EmailNotification).filter(
                EmailNotification.user_id == user_id,
                EmailNotification.source_account_id == source_account_id,
            ).delete(synchronize_session=False)
            memory_action = "deleted"

    return {
        "disconnected": True,
        "memory_action": memory_action,
        "preserved_tasks": updated_tasks,
    }


# ---------------------------------------------------------------------------
# Follow-Up Actions & Promotion to Existing Tasks
# ---------------------------------------------------------------------------
def list_follow_ups(
    user_id: str,
    *,
    status: Optional[str] = None,
    direction: Optional[str] = None,
) -> list[dict[str, Any]]:
    with get_db_session() as session:
        q = session.query(EmailFollowUp).filter(EmailFollowUp.user_id == user_id)
        if status:
            q = q.filter(EmailFollowUp.status == status)
        if direction:
            q = q.filter(EmailFollowUp.direction == direction)
        rows = q.order_by(EmailFollowUp.updated_at.desc()).limit(200).all()
        return [r.to_dict() for r in rows]


def update_follow_up_status(user_id: str, follow_up_id: str, new_status: str, note: Optional[str] = None) -> Optional[dict[str, Any]]:
    uid = parse_uuid(follow_up_id)
    if uid is None:
        raise ValueError("Invalid follow-up ID")
    if new_status not in ALLOWED_FOLLOW_UP_STATUSES:
        raise ValueError(f"Invalid status '{new_status}'")
    with get_db_session() as session:
        fu = session.query(EmailFollowUp).filter(EmailFollowUp.id == uid, EmailFollowUp.user_id == user_id).first()
        if fu is None:
            return None
        fu.status = new_status
        if note is not None:
            fu.resolution_note = note[:300]
        fu.updated_at = utcnow()
        session.flush()
        return fu.to_dict()


def promote_follow_up_to_task(
    user_id: str,
    follow_up_id: str,
    *,
    title: Optional[str] = None,
    due_date: Optional[str] = None,
    priority: str = "medium",
) -> Optional[dict[str, Any]]:
    """Explicit user action converting a time-bound follow-up into an `email`-tagged Amica task."""
    uid = parse_uuid(follow_up_id)
    if uid is None:
        raise ValueError("Invalid follow-up ID")
    with get_db_session() as session:
        fu = session.query(EmailFollowUp).filter(EmailFollowUp.id == uid, EmailFollowUp.user_id == user_id).first()
        if fu is None:
            return None
        mids = _load_json_list(fu.source_message_ids_json)
        fu_data = {
            "provider": fu.provider,
            "source_account_id": fu.source_account_id,
            "external_thread_id": fu.external_thread_id,
            "source_message_id": mids[-1] if mids else None,
            "source_status": fu.source_status,
            "reason": fu.reason,
            "counterparty": fu.counterparty,
            "follow_up_date": fu.follow_up_date.isoformat() if fu.follow_up_date else None,
        }

    task_title = (title or f"Follow up: {fu_data['counterparty'] or 'Email thread'}")[:255]
    task_dict, overlap = create_task_record(
        title=task_title,
        description=fu_data["reason"],
        due_date=due_date or fu_data["follow_up_date"],
        priority=priority,
        tags=["email"],
        source_type="email",
        source_provider=fu_data["provider"],
        source_account_id=fu_data["source_account_id"],
        source_thread_id=fu_data["external_thread_id"],
        source_message_id=fu_data["source_message_id"],
        source_status=fu_data["source_status"],
    )

    with get_db_session() as session:
        fu = session.query(EmailFollowUp).filter(EmailFollowUp.id == uid, EmailFollowUp.user_id == user_id).first()
        if fu is not None:
            fu.promoted_task_id = parse_uuid(task_dict["id"])
            fu.updated_at = utcnow()
    return {"task": task_dict, "overlap_warning": overlap}


# ---------------------------------------------------------------------------
# Task Proposals (Phase 4A) — Explicit Approval Gate
# ---------------------------------------------------------------------------
def list_task_proposals(user_id: str, *, status: Optional[str] = "pending") -> list[dict[str, Any]]:
    with get_db_session() as session:
        q = session.query(EmailTaskProposal).filter(EmailTaskProposal.user_id == user_id)
        if status and status != "all":
            q = q.filter(EmailTaskProposal.status == status)
        rows = q.order_by(EmailTaskProposal.created_at.desc()).limit(200).all()
        return [r.to_dict() for r in rows]


def approve_task_proposal(
    user_id: str,
    proposal_id: str,
    *,
    title: Optional[str] = None,
    description: Optional[str] = None,
    due_date: Optional[str] = None,
    due_time: Optional[str] = None,
    priority: Optional[str] = None,
) -> Optional[dict[str, Any]]:
    """
    Execute user-approved proposal against Amica's EXISTING `tasks` table.
    Supports create, update_deadline, and cancel_or_complete proposals.
    """
    uid = parse_uuid(proposal_id)
    if uid is None:
        raise ValueError("Invalid proposal ID")

    with get_db_session() as session:
        prop = (
            session.query(EmailTaskProposal)
            .filter(EmailTaskProposal.id == uid, EmailTaskProposal.user_id == user_id)
            .first()
        )
        if prop is None:
            return None
        if prop.status != "pending":
            raise ValueError(f"Proposal is already '{prop.status}'")
        p = prop.to_dict()

    eff_title = (title if title is not None else p["title"]).strip()[:255]
    eff_desc = description if description is not None else (p.get("description") or "")
    eff_due_date = due_date if due_date is not None else p.get("proposed_due_date")
    eff_due_time = due_time if due_time is not None else p.get("proposed_due_time")
    eff_priority = priority if priority is not None else p.get("priority", "medium")
    mids = p.get("source_message_ids") or []
    src_msg_id = mids[-1] if mids else None

    result_task: Optional[dict[str, Any]] = None
    overlap_info: dict[str, Any] = {"has_conflict": False, "conflicts": []}

    if p["proposal_kind"] == "update_deadline" and p.get("target_task_id"):
        result_task, overlap_info, code = update_task_record(
            p["target_task_id"],
            title=eff_title,
            description=eff_desc,
            due_date=eff_due_date,
            due_time=eff_due_time,
            priority=eff_priority,
            source_message_id=src_msg_id,
            source_status="available",
        )
        if code != "ok":
            raise ValueError(f"Target task could not be updated ({code})")
    elif p["proposal_kind"] == "cancel_or_complete" and p.get("target_task_id"):
        result_task, code = complete_task_record(p["target_task_id"], force=True, user_id=user_id)
        if code not in ("ok", "already_completed"):
            raise ValueError(f"Target task could not be completed ({code})")
    else:
        result_task, overlap_info = create_task_record(
            title=eff_title,
            description=eff_desc,
            due_date=eff_due_date,
            due_time=eff_due_time,
            priority=eff_priority,
            tags=["email"],
            source_type="email",
            source_provider=p["provider"],
            source_account_id=p["source_account_id"],
            source_thread_id=p["external_thread_id"],
            source_message_id=src_msg_id,
            source_status="available",
        )

    with get_db_session() as session:
        prop = (
            session.query(EmailTaskProposal)
            .filter(EmailTaskProposal.id == uid, EmailTaskProposal.user_id == user_id)
            .first()
        )
        if prop is not None:
            prop.status = "approved"
            if result_task and result_task.get("id"):
                prop.target_task_id = parse_uuid(result_task["id"])
            prop.updated_at = utcnow()
            updated_prop = prop.to_dict()
        else:
            updated_prop = p

    return {"proposal": updated_prop, "task": result_task, "overlap_warning": overlap_info}


def dismiss_task_proposal(user_id: str, proposal_id: str) -> Optional[dict[str, Any]]:
    uid = parse_uuid(proposal_id)
    if uid is None:
        raise ValueError("Invalid proposal ID")
    with get_db_session() as session:
        prop = (
            session.query(EmailTaskProposal)
            .filter(EmailTaskProposal.id == uid, EmailTaskProposal.user_id == user_id)
            .first()
        )
        if prop is None:
            return None
        prop.status = "dismissed"
        prop.updated_at = utcnow()
        session.flush()
        return prop.to_dict()


# ---------------------------------------------------------------------------
# Phase 4B — Contact Context & Inferred Cross-Thread Links
# ---------------------------------------------------------------------------
def list_contacts(user_id: str, limit: int = 100) -> list[dict[str, Any]]:
    with get_db_session() as session:
        rows = (
            session.query(EmailContactContext)
            .filter(EmailContactContext.user_id == user_id)
            .order_by(EmailContactContext.last_interaction_at.desc())
            .limit(max(1, min(200, limit)))
            .all()
        )
        return [r.to_dict() for r in rows]


def update_contact(
    user_id: str,
    contact_id: str,
    *,
    display_name: Optional[str] = None,
    organization: Optional[str] = None,
    role: Optional[str] = None,
    context_summary: Optional[str] = None,
) -> Optional[dict[str, Any]]:
    uid = parse_uuid(contact_id)
    if uid is None:
        raise ValueError("Invalid contact ID")
    with get_db_session() as session:
        c = (
            session.query(EmailContactContext)
            .filter(EmailContactContext.id == uid, EmailContactContext.user_id == user_id)
            .first()
        )
        if c is None:
            return None
        if display_name is not None:
            c.display_name = display_name.strip()[:255] or None
        if organization is not None:
            c.organization = organization.strip()[:255] or None
        if role is not None:
            c.role = role.strip()[:150] or None
        if context_summary is not None:
            c.context_summary = context_summary.strip()[:500] or None
        c.user_corrected = True
        c.updated_at = utcnow()
        session.flush()
        return c.to_dict()


def list_cross_thread_links(user_id: str, *, include_dismissed: bool = False) -> list[dict[str, Any]]:
    with get_db_session() as session:
        q = session.query(EmailCrossThreadLink).filter(EmailCrossThreadLink.user_id == user_id)
        if not include_dismissed:
            q = q.filter(EmailCrossThreadLink.status != "dismissed")
        rows = q.order_by(EmailCrossThreadLink.updated_at.desc()).limit(100).all()
        return [r.to_dict() for r in rows]


def update_cross_thread_link(user_id: str, link_id: str, *, status: str) -> Optional[dict[str, Any]]:
    uid = parse_uuid(link_id)
    if uid is None:
        raise ValueError("Invalid link ID")
    if status not in ("active", "confirmed", "dismissed"):
        raise ValueError(f"Invalid link status '{status}'")
    with get_db_session() as session:
        link = (
            session.query(EmailCrossThreadLink)
            .filter(EmailCrossThreadLink.id == uid, EmailCrossThreadLink.user_id == user_id)
            .first()
        )
        if link is None:
            return None
        link.status = status
        if status == "confirmed":
            link.is_inferred = False
        link.updated_at = utcnow()
        session.flush()
        return link.to_dict()


def detect_inferred_cross_thread_links(user_id: str, source_account_id: str, provider: str = "gmail") -> int:
    """
    Lightweight deterministic cross-thread linker (Phase 4B) matching separate provider
    threads that share distinctive normalized subject stems or recurring Level B topics.
    Always marks links `is_inferred=True` so users can confirm or dismiss them.
    """
    created = 0
    stop_words = {"re", "fwd", "fw", "the", "and", "for", "with", "update", "follow", "hello", "your", "from", "about"}
    with get_db_session() as session:
        threads = (
            session.query(EmailThreadMemory)
            .filter(
                EmailThreadMemory.user_id == user_id,
                EmailThreadMemory.source_account_id == source_account_id,
            )
            .order_by(EmailThreadMemory.updated_at.desc())
            .limit(40)
            .all()
        )
        token_sets: list[tuple[EmailThreadMemory, set[str]]] = []
        for t in threads:
            tokens = {
                tok
                for tok in re.findall(r"[a-z0-9]{4,}", (t.subject or "").lower())
                if tok not in stop_words
            }
            if len(tokens) >= 2:
                token_sets.append((t, tokens))

        for i in range(len(token_sets)):
            ta, set_a = token_sets[i]
            for j in range(i + 1, len(token_sets)):
                tb, set_b = token_sets[j]
                if ta.external_thread_id == tb.external_thread_id:
                    continue
                shared = sorted(set_a & set_b)
                if len(shared) >= 2:
                    id_a, id_b = sorted([ta.external_thread_id, tb.external_thread_id])
                    exists = (
                        session.query(EmailCrossThreadLink)
                        .filter(
                            EmailCrossThreadLink.user_id == user_id,
                            EmailCrossThreadLink.source_account_id == source_account_id,
                            EmailCrossThreadLink.thread_id_a == id_a,
                            EmailCrossThreadLink.thread_id_b == id_b,
                        )
                        .first()
                    )
                    if exists is None:
                        session.add(
                            EmailCrossThreadLink(
                                user_id=user_id,
                                provider=provider,
                                source_account_id=source_account_id,
                                thread_id_a=id_a,
                                thread_id_b=id_b,
                                topic_label=" ".join(shared[:4]).title(),
                                rationale=f"Shared distinctive keywords: {', '.join(shared[:5])}",
                                is_inferred=True,
                                status="active",
                            )
                        )
                        created += 1
    return created


def get_email_briefing_signals(user_id: str) -> dict[str, Any]:
    """Return compact email signals (urgent unread alerts, open follow-ups, pending task proposals) for /briefing."""
    with get_db_session() as session:
        unread_urgent = (
            session.query(EmailNotification)
            .filter(
                EmailNotification.user_id == user_id,
                EmailNotification.is_read.is_(False),
                EmailNotification.is_dismissed.is_(False),
                EmailNotification.level.in_(("immediate_alert", "urgent")),
            )
            .order_by(EmailNotification.created_at.desc())
            .limit(5)
            .all()
        )
        pending_proposals = (
            session.query(EmailTaskProposal)
            .filter(
                EmailTaskProposal.user_id == user_id,
                EmailTaskProposal.status == "pending",
            )
            .count()
        )
        open_waiting_user = (
            session.query(EmailFollowUp)
            .filter(
                EmailFollowUp.user_id == user_id,
                EmailFollowUp.status == "open",
                EmailFollowUp.direction == "waiting_for_user",
            )
            .count()
        )
        return {
            "unread_urgent_alerts": [n.to_dict() for n in unread_urgent],
            "pending_task_proposals": pending_proposals,
            "open_waiting_for_user": open_waiting_user,
        }
