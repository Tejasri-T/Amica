"""
Amica — Durable Incremental Email Sync Engine & Periodic Monitor
Implements:
- Phase 1A initial bounded 30-day metadata sync (supports zero-LLM mode).
- Phase 2 selective screening (transient snippet discarded after Stage 2) +
  ephemeral body fetch (TTL cache, never persisted to DB or logs) + LLM analysis.
- Phase 3 durable periodic backend monitoring:
  - Default interval: 180 minutes (3 hours), in-app important-only, event-driven off.
  - Per-account asyncio.Lock preventing overlapping manual/scheduled checks.
  - Per-message idempotent processing states (`pending | screened_skipped | processed | failed`).
  - Advances and persists `sync_cursor` ONLY when ALL messages in the batch are
    safely accounted for (never silently skipping failed messages!).
  - Controlled bounded fallback resync on `ProviderCursorExpiredError`.
  - Separates LLM classification from deterministic notification rules with dedup.
"""

from __future__ import annotations

import asyncio
import json
import logging
from datetime import datetime, timedelta, timezone
from typing import Any, Optional

from sqlalchemy.exc import IntegrityError

from database import get_db_session, resolve_timezone, utcnow

from .analyzer import (
    _fallback_analyze_email,
    _last_analysis_used_fallback,
    analyze_email_message,
)
from .gmail_adapter import get_provider_adapter
from .memory_store import (
    detect_inferred_cross_thread_links,
    get_thread_memory_detail,
    list_follow_ups,
    mark_source_status_for_message,
    persist_analysis_results,
)
from .models import (
    EmailAccount,
    EmailMessageMeta,
    EmailNotification,
)
from .pending_actions import expire_pending_email_actions
from .provider import (
    EmailProviderAdapter,
    NormalizedMessageMeta,
    NormalizedOriginalMessage,
    ProviderAccessRevokedError,
    ProviderCursorExpiredError,
    ProviderNotFoundError,
    ProviderUnavailableError,
)
from .screening import screen_message_metadata
from .security import (
    decrypt_secret,
    encrypt_secret,
    get_ephemeral_cache,
    sanitize_log_error,
)

logger = logging.getLogger("amica.email.sync")

LLM_CIRCUIT_BREAKER_THRESHOLD = 2

_account_locks: dict[str, asyncio.Lock] = {}
_account_locks_loop: Optional[asyncio.AbstractEventLoop] = None
_monitor_task: Optional[asyncio.Task] = None
_monitor_stop_event: Optional[asyncio.Event] = None
_active_sync_accounts: set[str] = set()


def _get_account_lock(account_id: str) -> asyncio.Lock:
    global _account_locks, _account_locks_loop
    loop = asyncio.get_running_loop()
    if _account_locks_loop is not loop:
        _account_locks = {}
        _account_locks_loop = loop
    lock = _account_locks.get(account_id)
    if lock is None:
        lock = asyncio.Lock()
        _account_locks[account_id] = lock
    return lock


def is_account_syncing(account_id: str) -> bool:
    return str(account_id) in _active_sync_accounts


# ---------------------------------------------------------------------------
# Token Loading & Auto-Refresh
# ---------------------------------------------------------------------------
async def load_and_refresh_tokens(
    account_id: Any,
    adapter: EmailProviderAdapter,
) -> dict[str, Any]:
    """Decrypt stored tokens and refresh transparently when expired or near expiry."""
    with get_db_session() as session:
        acct = session.query(EmailAccount).filter(EmailAccount.id == account_id).first()
        if acct is None or not acct.encrypted_tokens:
            raise ProviderAccessRevokedError("Email account is not connected.")
        raw_json = decrypt_secret(acct.encrypted_tokens)
        tokens: dict[str, Any] = json.loads(raw_json)
        acct_email = acct.account_email
        acct_name = acct.display_name

    tokens.setdefault("account_email", acct_email)
    tokens.setdefault("display_name", acct_name)

    exp_str = tokens.get("expires_at")
    needs_refresh = False
    if exp_str:
        try:
            exp_dt = datetime.fromisoformat(exp_str)
            if exp_dt.tzinfo is not None:
                exp_dt = exp_dt.astimezone(timezone.utc).replace(tzinfo=None)
            if utcnow() >= (exp_dt - timedelta(seconds=90)):
                needs_refresh = True
        except ValueError:
            needs_refresh = False

    if needs_refresh and tokens.get("refresh_token"):
        refreshed = await adapter.refresh_tokens(tokens)
        updated_tokens = {
            "access_token": refreshed.access_token,
            "refresh_token": refreshed.refresh_token or tokens.get("refresh_token"),
            "expires_at": refreshed.expires_at.isoformat() if refreshed.expires_at else None,
            "scopes": refreshed.scopes or tokens.get("scopes", []),
            "account_email": acct_email,
            "display_name": acct_name,
        }
        with get_db_session() as session:
            acct = session.query(EmailAccount).filter(EmailAccount.id == account_id).first()
            if acct is not None:
                acct.encrypted_tokens = encrypt_secret(json.dumps(updated_tokens))
                acct.scopes_json = json.dumps(updated_tokens["scopes"])
                acct.updated_at = utcnow()
        return updated_tokens

    return tokens


# ---------------------------------------------------------------------------
# Ephemeral Original Retrieval (Cache-Backed, TTL-Bounded, Zero DB Body Mirror)
# ---------------------------------------------------------------------------
async def fetch_original_ephemeral(
    *,
    user_id: str,
    account_id: Any,
    external_message_id: str,
    adapter: Optional[EmailProviderAdapter] = None,
    bypass_cache: bool = False,
) -> tuple[Optional[NormalizedOriginalMessage], str]:
    """
    Retrieve an original email from the authoritative provider with short-lived
    TTL ephemeral caching. If unavailable/revoked/unknown, updates `source_status`
    orthogonally without deleting Email Memory or Tasks.
    Returns (original_or_None, source_status).
    """
    acct_key = str(account_id)
    cache = get_ephemeral_cache()
    if not bypass_cache:
        cached = cache.get(acct_key, "original", external_message_id)
        if cached is not None:
            return cached, "available"

    if adapter is None:
        with get_db_session() as session:
            acct = session.query(EmailAccount).filter(EmailAccount.id == account_id).first()
            if acct is None or acct.status == "disconnected":
                return None, "access_revoked"
            adapter = get_provider_adapter(acct.provider)

    try:
        tokens = await load_and_refresh_tokens(account_id, adapter)
        original = await adapter.get_message_original(tokens, external_message_id)
        cache.set(acct_key, "original", external_message_id, original)
        return original, "available"
    except ProviderNotFoundError:
        mark_source_status_for_message(user_id, acct_key, external_message_id, "unavailable")
        return None, "unavailable"
    except ProviderAccessRevokedError:
        mark_source_status_for_message(user_id, acct_key, external_message_id, "access_revoked")
        return None, "access_revoked"
    except ProviderUnavailableError:
        mark_source_status_for_message(user_id, acct_key, external_message_id, "unknown")
        return None, "unknown"


# ---------------------------------------------------------------------------
# Deterministic Notification Rules (Separate from LLM Classification)
# ---------------------------------------------------------------------------
def _evaluate_and_create_notification(
    *,
    user_id: str,
    account: dict[str, Any],
    meta: NormalizedMessageMeta,
    urgency_level: str,
    summary: str,
) -> Optional[str]:
    """
    Separate deterministic alerting policy from LLM classification.
    Levels: 'important' | 'urgent' | 'immediate_alert' (deduplicated).
    """
    if (meta.folder_role or "").lower() == "sent":
        return None
    if not account.get("in_app_alerts_enabled", True):
        return None

    threshold = account.get("alert_threshold", "urgent_important")
    notif_level: Optional[str] = None
    if urgency_level == "urgent_important" and threshold in ("urgent_important", "important"):
        notif_level = "immediate_alert"
    elif urgency_level == "urgent" and threshold in ("urgent_important", "important"):
        notif_level = "urgent"
    elif urgency_level == "important" and threshold in ("urgent_important", "important"):
        notif_level = "important"

    if notif_level is None:
        return None

    source_account_id = str(account["id"])
    with get_db_session() as session:
        existing = (
            session.query(EmailNotification)
            .filter(
                EmailNotification.user_id == user_id,
                EmailNotification.source_account_id == source_account_id,
                EmailNotification.external_message_id == meta.external_message_id,
                EmailNotification.level == notif_level,
            )
            .first()
        )
        if existing is not None:
            return None
        try:
            session.add(
                EmailNotification(
                    user_id=user_id,
                    provider=meta.provider,
                    source_account_id=source_account_id,
                    external_thread_id=meta.external_thread_id,
                    external_message_id=meta.external_message_id,
                    level=notif_level,
                    title=(meta.subject or "Important email")[:255],
                    summary=(summary or meta.subject or "")[:400],
                    is_read=False,
                    is_dismissed=False,
                )
            )
            session.flush()
            return notif_level
        except IntegrityError:
            session.rollback()
            return None


# ---------------------------------------------------------------------------
# Per-Account Sync Runner (Idempotent + Safe Cursor Advancement)
# ---------------------------------------------------------------------------
async def run_account_sync(
    account_id: Any,
    *,
    run_llm_analysis: bool = True,
    adapter_override: Optional[EmailProviderAdapter] = None,
    max_results: int = 100,
) -> dict[str, Any]:
    """
    Execute an incremental sync for one connected account under a per-account lock.
    - Tracks per-message idempotent processing_state (`pending | screened_skipped | processed | failed`).
    - Advances `sync_cursor` ONLY when zero messages in the batch are left `failed`.
    - Performs bounded fallback resync if provider reports an expired cursor.
    """
    acct_key = str(account_id)
    lock = _get_account_lock(acct_key)
    if lock.locked():
        return {"ok": False, "skipped_reason": "sync_already_in_progress", "account_id": acct_key}

    async with lock:
        _active_sync_accounts.add(acct_key)
        stats: dict[str, Any] = {
            "ok": True,
            "account_id": acct_key,
            "fetched": 0,
            "duplicates": 0,
            "screened_skipped": 0,
            "processed": 0,
            "failed": 0,
            "llm_fallback": 0,
            "llm_circuit_opened": False,
            "notifications_created": 0,
            "cursor_advanced": False,
            "fallback_resync": False,
        }
        try:
            with get_db_session() as session:
                acct = session.query(EmailAccount).filter(EmailAccount.id == account_id).first()
                if acct is None or acct.status == "disconnected":
                    return {"ok": False, "skipped_reason": "account_not_connected", "account_id": acct_key}
                acct_snapshot = acct.to_dict()
                acct_uuid = acct.id
                user_id = acct.user_id
                provider = acct.provider
                current_cursor = acct.sync_cursor
                history_window_days = int(acct.history_window_days or 30)
                interval_minutes = max(15, int(acct.check_interval_minutes or 180))

            adapter = adapter_override or get_provider_adapter(provider)
            tokens = await load_and_refresh_tokens(acct_uuid, adapter)

            # Fetch incremental metadata batch (with controlled fallback if cursor expired)
            try:
                sync_res = await adapter.sync_incremental(
                    tokens,
                    current_cursor,
                    history_window_days=history_window_days,
                    max_results=max_results,
                )
            except ProviderCursorExpiredError:
                logger.warning("Sync cursor expired for account=%s; performing bounded %dd fallback resync", acct_key, history_window_days)
                stats["fallback_resync"] = True
                sync_res = await adapter.sync_incremental(
                    tokens,
                    None,
                    history_window_days=history_window_days,
                    max_results=max_results,
                )

            # Propagate provider-reported deletions orthogonally (NEVER deletes Tasks!)
            for deleted_mid in sync_res.deleted_message_ids:
                mark_source_status_for_message(user_id, acct_key, deleted_mid, "unavailable")

            # Also retry any previously `failed` messages from prior partial batches
            with get_db_session() as session:
                failed_rows = (
                    session.query(EmailMessageMeta)
                    .filter(
                        EmailMessageMeta.account_id == acct_uuid,
                        EmailMessageMeta.processing_state == "failed",
                        EmailMessageMeta.source_status == "available",
                    )
                    .limit(30)
                    .all()
                )
                retry_ids = [r.external_message_id for r in failed_rows]

            # Build ordered unique candidate metadata list
            seen_batch_ids: set[str] = set()
            candidates: list[NormalizedMessageMeta] = []
            for meta in sync_res.messages:
                if meta.external_message_id and meta.external_message_id not in seen_batch_ids:
                    seen_batch_ids.add(meta.external_message_id)
                    candidates.append(meta)

            for rmid in retry_ids:
                if rmid not in seen_batch_ids:
                    try:
                        candidates.append(await adapter.get_message_metadata(tokens, rmid))
                        seen_batch_ids.add(rmid)
                    except ProviderNotFoundError:
                        mark_source_status_for_message(user_id, acct_key, rmid, "unavailable")
                    except Exception:
                        stats["failed"] += 1

            stats["fetched"] = len(candidates)
            _, user_tz = resolve_timezone(user_id=user_id)
            batch_has_failure = stats["failed"] > 0
            llm_consecutive_failures = 0
            llm_circuit_open = False

            for meta in candidates:
                # 1. Check idempotent existing state (skip already processed/screened_skipped)
                with get_db_session() as session:
                    existing = (
                        session.query(EmailMessageMeta)
                        .filter(
                            EmailMessageMeta.account_id == acct_uuid,
                            EmailMessageMeta.external_message_id == meta.external_message_id,
                        )
                        .first()
                    )
                    already_done = (
                        existing is not None
                        and existing.processing_state in ("processed", "screened_skipped")
                    )

                if already_done:
                    stats["duplicates"] += 1
                    continue

                # 2. Upsert minimal normalized metadata (NO body, NO transient snippet!)
                decision = screen_message_metadata(meta, is_duplicate=False)
                with get_db_session() as session:
                    row = (
                        session.query(EmailMessageMeta)
                        .filter(
                            EmailMessageMeta.account_id == acct_uuid,
                            EmailMessageMeta.external_message_id == meta.external_message_id,
                        )
                        .first()
                    )
                    if row is None:
                        row = EmailMessageMeta(
                            user_id=user_id,
                            account_id=acct_uuid,
                            provider=meta.provider,
                            external_message_id=meta.external_message_id,
                            external_thread_id=meta.external_thread_id,
                            folder_role=meta.folder_role,
                            sender=meta.sender[:320],
                            recipients_json=json.dumps(meta.recipients[:20]),
                            cc_json=json.dumps(meta.cc[:20]),
                            subject=meta.subject[:512],
                            sent_at=meta.sent_at,
                            has_attachments=bool(meta.has_attachments),
                            attachment_names_json=json.dumps(meta.attachment_names[:20]),
                            labels_json=json.dumps(meta.labels[:30]),
                            in_reply_to=meta.in_reply_to,
                            references_json=json.dumps(meta.references[:20]),
                            rfc_message_id=meta.rfc_message_id,
                            is_bulk_or_list=bool(meta.is_bulk_or_list),
                            screening_outcome=decision.outcome,
                            screening_reason=decision.reason[:300],
                            processing_state=(
                                "screened_skipped" if decision.outcome == "skipped_noise" else "pending"
                            ),
                            source_status="available",
                        )
                        session.add(row)
                    else:
                        row.screening_outcome = decision.outcome
                        row.screening_reason = decision.reason[:300]
                        if decision.outcome == "skipped_noise":
                            row.processing_state = "screened_skipped"
                        row.processing_attempts = int(row.processing_attempts or 0) + 1
                        row.updated_at = utcnow()

                # Discard transient snippet immediately after Stage 2 screening
                meta.transient_snippet = ""

                if decision.outcome == "skipped_noise":
                    stats["screened_skipped"] += 1
                    continue

                if not run_llm_analysis:
                    # Phase 1A zero-LLM mode: metadata persisted, left pending for Phase 2 analysis
                    continue

                # 3. Selective ephemeral body retrieval + LLM Analysis (Phase 2)
                try:
                    original, src_status = await fetch_original_ephemeral(
                        user_id=user_id,
                        account_id=acct_uuid,
                        external_message_id=meta.external_message_id,
                        adapter=adapter,
                    )
                    if original is None:
                        if src_status == "unavailable":
                            # Permanently unavailable — mark skipped rather than blocking cursor forever
                            with get_db_session() as session:
                                row = (
                                    session.query(EmailMessageMeta)
                                    .filter(
                                        EmailMessageMeta.account_id == acct_uuid,
                                        EmailMessageMeta.external_message_id == meta.external_message_id,
                                    )
                                    .first()
                                )
                                if row is not None:
                                    row.processing_state = "screened_skipped"
                                    row.source_status = "unavailable"
                            continue
                        raise ProviderUnavailableError(f"Original message retrieval status: {src_status}")

                    thread_detail = get_thread_memory_detail(user_id, meta.external_thread_id)
                    existing_summary = thread_detail["summary"] if thread_detail else ""
                    existing_level_b = thread_detail["knowledge_records"] if thread_detail else []
                    open_fus = [
                        f for f in list_follow_ups(user_id, status="open")
                        if f["external_thread_id"] == meta.external_thread_id
                    ]

                    if llm_circuit_open:
                        analysis = _fallback_analyze_email(
                            original,
                            existing_thread_summary=existing_summary,
                        )
                        stats["llm_fallback"] += 1
                    else:
                        _last_analysis_used_fallback.set(False)
                        analysis = await analyze_email_message(
                            original,
                            existing_thread_summary=existing_summary,
                            existing_level_b=existing_level_b,
                            existing_open_followups=open_fus,
                            user_email=acct_snapshot["account_email"],
                            user_timezone=user_tz,
                        )
                        if _last_analysis_used_fallback.get():
                            stats["llm_fallback"] += 1
                            llm_consecutive_failures += 1
                            pool_exhausted = False
                            try:
                                from llm_router import get_router_registry

                                reg = get_router_registry()
                                if reg.is_roulette_enabled():
                                    pool_exhausted = not reg.get_health_summary().get("llm_ready", True)
                            except Exception:
                                pool_exhausted = False

                            if pool_exhausted or llm_consecutive_failures >= LLM_CIRCUIT_BREAKER_THRESHOLD:
                                llm_circuit_open = True
                                stats["llm_circuit_opened"] = True
                                reason = (
                                    "all routed chat models are cooling down"
                                    if pool_exhausted
                                    else f"{llm_consecutive_failures} consecutive LLM failures"
                                )
                                logger.warning(
                                    "Email sync LLM circuit breaker opened for account=%s (%s); "
                                    "using deterministic fallback for remaining messages in this batch.",
                                    acct_key,
                                    reason,
                                )
                        else:
                            llm_consecutive_failures = 0
                    persist_analysis_results(
                        user_id=user_id,
                        account_id=acct_uuid,
                        meta=meta,
                        analysis=analysis,
                        default_timezone=user_tz,
                    )
                    stats["processed"] += 1

                    # Deterministic in-app alerting (separate from LLM classification)
                    notif_level = _evaluate_and_create_notification(
                        user_id=user_id,
                        account=acct_snapshot,
                        meta=meta,
                        urgency_level=analysis.urgency_level,
                        summary=analysis.thread_summary,
                    )
                    if notif_level:
                        stats["notifications_created"] += 1
                except Exception as exc:
                    batch_has_failure = True
                    stats["failed"] += 1
                    err_clean = sanitize_log_error(str(exc))
                    logger.warning(
                        "Failed processing message %s (account=%s): %s",
                        meta.external_message_id,
                        acct_key,
                        err_clean,
                    )
                    with get_db_session() as session:
                        row = (
                            session.query(EmailMessageMeta)
                            .filter(
                                EmailMessageMeta.account_id == acct_uuid,
                                EmailMessageMeta.external_message_id == meta.external_message_id,
                            )
                            .first()
                        )
                        if row is not None:
                            row.processing_state = "failed"
                            row.last_error = err_clean
                            row.updated_at = utcnow()

            # Phase 4B cross-thread inference (best effort, never fails sync)
            if run_llm_analysis and stats["processed"] > 0:
                try:
                    detect_inferred_cross_thread_links(user_id, acct_key, provider=provider)
                except Exception:
                    logger.debug("Cross-thread link detection skipped after error", exc_info=True)

            # Advance sync_cursor ONLY when ALL messages in the batch are safely accounted for!
            now = utcnow()
            with get_db_session() as session:
                acct = session.query(EmailAccount).filter(EmailAccount.id == acct_uuid).first()
                if acct is not None:
                    acct.last_checked_at = now
                    acct.next_check_at = now + timedelta(minutes=interval_minutes)
                    if not batch_has_failure and sync_res.next_cursor:
                        acct.sync_cursor = sync_res.next_cursor
                        stats["cursor_advanced"] = True
                        acct.last_error = None
                        acct.status = "connected"
                    elif batch_has_failure:
                        acct.last_error = f"Partial batch: {stats['failed']} message(s) failed and will retry next cycle."
                    acct.updated_at = now

            return stats
        except ProviderAccessRevokedError as exc:
            err_clean = sanitize_log_error(str(exc))
            with get_db_session() as session:
                acct = session.query(EmailAccount).filter(EmailAccount.id == account_id).first()
                if acct is not None:
                    acct.status = "access_revoked"
                    acct.last_error = err_clean
                    acct.updated_at = utcnow()
            return {"ok": False, "error": err_clean, "account_id": acct_key, "status": "access_revoked"}
        except Exception as exc:
            err_clean = sanitize_log_error(str(exc))
            logger.exception("Email sync error for account=%s", acct_key)
            with get_db_session() as session:
                acct = session.query(EmailAccount).filter(EmailAccount.id == account_id).first()
                if acct is not None:
                    acct.last_error = err_clean
                    acct.updated_at = utcnow()
            return {"ok": False, "error": err_clean, "account_id": acct_key}
        finally:
            _active_sync_accounts.discard(acct_key)


# ---------------------------------------------------------------------------
# Backend-Driven Periodic Monitoring Loop (Independent of Frontend Tab)
# ---------------------------------------------------------------------------
async def _monitor_loop(stop_event: asyncio.Event, poll_seconds: float = 60.0) -> None:
    """Periodically check due connected accounts and purge expired ephemeral cache entries."""
    cache = get_ephemeral_cache()
    while not stop_event.is_set():
        try:
            cache.purge_expired()
            expire_pending_email_actions()
            now = utcnow()
            due_account_ids: list[Any] = []
            with get_db_session() as session:
                accounts = (
                    session.query(EmailAccount)
                    .filter(
                        EmailAccount.status == "connected",
                        EmailAccount.monitoring_paused.is_(False),
                    )
                    .all()
                )
                for acct in accounts:
                    if acct.next_check_at is None or acct.next_check_at <= now:
                        due_account_ids.append(acct.id)

            for aid in due_account_ids:
                if stop_event.is_set():
                    break
                try:
                    await run_account_sync(aid, run_llm_analysis=True)
                except Exception:
                    logger.exception("Scheduled email sync failed for account=%s", aid)
        except Exception:
            logger.exception("Unhandled error in email monitor loop")

        try:
            await asyncio.wait_for(stop_event.wait(), timeout=poll_seconds)
        except asyncio.TimeoutError:
            continue


def start_email_monitor() -> None:
    """Start the background periodic email monitor task (idempotent)."""
    global _monitor_task, _monitor_stop_event
    if _monitor_task is not None and not _monitor_task.done():
        return
    _monitor_stop_event = asyncio.Event()
    _monitor_task = asyncio.create_task(_monitor_loop(_monitor_stop_event))
    logger.info("Email periodic monitor started (poll=60s, default account interval=180m).")


async def stop_email_monitor() -> None:
    """Stop the background periodic email monitor cleanly."""
    global _monitor_task, _monitor_stop_event
    if _monitor_stop_event is not None:
        _monitor_stop_event.set()
    if _monitor_task is not None:
        _monitor_task.cancel()
        try:
            await _monitor_task
        except (asyncio.CancelledError, Exception):
            pass
    _monitor_task = None
    _monitor_stop_event = None
