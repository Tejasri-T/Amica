"""
Amica — Gmail REST API v1 Provider Adapter
Implements the 7-operation EmailProviderAdapter over httpx with:
- Least-privilege OAuth scopes (gmail.readonly for read/search; gmail.compose for drafts/send;
  NEVER requests destructive gmail.modify or full https://mail.google.com/ scopes).
- Strict host allowlist validation.
- Native Gmail search translation (includes Archived mail by default; excludes Spam/Trash
  unless explicitly requested).
- Safe MIME body extraction (text/plain preferred, HTML tag-stripped fallback) and attachment
  indicators without downloading attachment contents.
- Zero raw email body/snippet/token logging.
"""

from __future__ import annotations

import base64
import email.utils
import html
import logging
import os
import re
import urllib.parse
from datetime import datetime, timedelta, timezone
from email.message import EmailMessage
from typing import Any, Optional

import httpx

from .provider import (
    AttachmentIndicator,
    AuthTokens,
    DraftRequest,
    EmailProviderAdapter,
    NormalizedMessageMeta,
    NormalizedOriginalMessage,
    ProviderAccessRevokedError,
    ProviderConfigError,
    ProviderCursorExpiredError,
    ProviderNotFoundError,
    ProviderUnavailableError,
    SearchFilter,
    SyncResult,
)
from .security import sanitize_header_value, sanitize_log_error

logger = logging.getLogger("amica.email.gmail")

GMAIL_API_BASE = "https://gmail.googleapis.com/gmail/v1/users/me"
GOOGLE_AUTH_URL = "https://accounts.google.com/o/oauth2/v2/auth"
GOOGLE_TOKEN_URL = "https://oauth2.googleapis.com/token"
GOOGLE_REVOKE_URL = "https://oauth2.googleapis.com/revoke"
GOOGLE_USERINFO_URL = "https://www.googleapis.com/oauth2/v3/userinfo"

ALLOWED_GMAIL_HOSTS = frozenset(
    {"gmail.googleapis.com", "oauth2.googleapis.com", "accounts.google.com", "www.googleapis.com"}
)

# Least-privilege scopes (NO gmail.modify, NO https://mail.google.com/)
GMAIL_READ_SCOPES: tuple[str, ...] = (
    "openid",
    "email",
    "profile",
    "https://www.googleapis.com/auth/gmail.readonly",
)
GMAIL_COMPOSE_SCOPES: tuple[str, ...] = (
    *GMAIL_READ_SCOPES,
    "https://www.googleapis.com/auth/gmail.compose",
)

_METADATA_HEADERS: tuple[str, ...] = (
    "From",
    "To",
    "Cc",
    "Subject",
    "Date",
    "Message-ID",
    "Message-Id",
    "In-Reply-To",
    "References",
    "List-Unsubscribe",
    "List-Id",
    "Precedence",
    "Auto-Submitted",
)

_HTML_SCRIPT_STYLE_RE = re.compile(r"<(script|style)[^>]*>.*?</\1>", re.IGNORECASE | re.DOTALL)
_HTML_TAG_RE = re.compile(r"<[^>]+>")
_HTML_BREAK_RE = re.compile(r"<(?:br|/p|/div|/li|/tr)\b[^>]*>", re.IGNORECASE)


def _strip_html_to_text(raw_html: str) -> str:
    text = _HTML_SCRIPT_STYLE_RE.sub(" ", raw_html or "")
    text = _HTML_BREAK_RE.sub("\n", text)
    text = _HTML_TAG_RE.sub(" ", text)
    text = html.unescape(text)
    lines = [re.sub(r"[ \t]+", " ", line).strip() for line in text.splitlines()]
    return "\n".join(line for line in lines if line)


def _b64url_decode(data: str) -> bytes:
    if not data:
        return b""
    padded = data + "=" * (-len(data) % 4)
    return base64.urlsafe_b64decode(padded.encode("ascii"))


def _parse_address_list(raw: str) -> list[str]:
    if not raw:
        return []
    pairs = email.utils.getaddresses([raw])
    out: list[str] = []
    for name, addr in pairs:
        addr_clean = addr.strip()
        if not addr_clean:
            continue
        if name.strip():
            out.append(f"{name.strip()} <{addr_clean}>")
        else:
            out.append(addr_clean)
    return out


def _parse_email_date(raw_date: str, internal_date_ms: Optional[str] = None) -> Optional[datetime]:
    if raw_date:
        try:
            dt = email.utils.parsedate_to_datetime(raw_date)
            if dt.tzinfo is not None:
                return dt.astimezone(timezone.utc).replace(tzinfo=None)
            return dt
        except Exception:
            pass
    if internal_date_ms:
        try:
            ms = int(internal_date_ms)
            return datetime.fromtimestamp(ms / 1000.0, tz=timezone.utc).replace(tzinfo=None)
        except Exception:
            pass
    return None


def _headers_map(payload: dict[str, Any]) -> dict[str, str]:
    headers: dict[str, str] = {}
    for item in payload.get("headers") or []:
        name = str(item.get("name") or "").strip().lower()
        value = str(item.get("value") or "").strip()
        if name and name not in headers:
            headers[name] = value
    return headers


def _detect_folder_role(label_ids: list[str]) -> str:
    label_set = {lbl.upper() for lbl in label_ids}
    if "TRASH" in label_set:
        return "trash"
    if "SPAM" in label_set:
        return "spam"
    if "DRAFT" in label_set:
        return "draft"
    if "SENT" in label_set:
        return "sent"
    if "INBOX" in label_set:
        return "inbox"
    return "archive"


def _extract_attachments_from_payload(payload: dict[str, Any]) -> list[AttachmentIndicator]:
    attachments: list[AttachmentIndicator] = []

    def _walk(part: dict[str, Any]) -> None:
        filename = str(part.get("filename") or "").strip()
        body = part.get("body") or {}
        if filename:
            attachments.append(
                AttachmentIndicator(
                    filename=filename[:200],
                    mime_type=str(part.get("mimeType") or "application/octet-stream"),
                    size_bytes=int(body.get("size") or 0),
                    inspected=False,
                )
            )
        for child in part.get("parts") or []:
            _walk(child)

    _walk(payload)
    return attachments


def _extract_body_from_payload(payload: dict[str, Any]) -> tuple[str, str]:
    plain_parts: list[str] = []
    html_parts: list[str] = []

    def _walk(part: dict[str, Any]) -> None:
        mime = str(part.get("mimeType") or "").lower()
        filename = str(part.get("filename") or "").strip()
        body = part.get("body") or {}
        data = body.get("data")
        if data and not filename:
            try:
                decoded = _b64url_decode(data).decode("utf-8", errors="replace")
            except Exception:
                decoded = ""
            if mime == "text/plain" and decoded.strip():
                plain_parts.append(decoded)
            elif mime == "text/html" and decoded.strip():
                html_parts.append(decoded)
        for child in part.get("parts") or []:
            _walk(child)

    _walk(payload)
    if plain_parts:
        return "\n\n".join(plain_parts).strip(), "text/plain"
    if html_parts:
        return _strip_html_to_text("\n\n".join(html_parts)).strip(), "text/html"
    return "", "empty"


def _normalize_gmail_metadata(raw_msg: dict[str, Any]) -> NormalizedMessageMeta:
    payload = raw_msg.get("payload") or {}
    hmap = _headers_map(payload)
    label_ids = [str(x) for x in (raw_msg.get("labelIds") or [])]
    attachments = _extract_attachments_from_payload(payload)
    precedence = hmap.get("precedence", "").lower()
    auto_submitted = hmap.get("auto-submitted", "").lower()
    is_bulk = bool(
        hmap.get("list-unsubscribe")
        or hmap.get("list-id")
        or precedence in ("bulk", "list", "junk")
        or (auto_submitted and auto_submitted != "no")
    )
    refs_raw = hmap.get("references", "")
    refs = [tok.strip() for tok in refs_raw.split() if tok.strip()]
    return NormalizedMessageMeta(
        provider="gmail",
        external_message_id=str(raw_msg.get("id") or ""),
        external_thread_id=str(raw_msg.get("threadId") or raw_msg.get("id") or ""),
        folder_role=_detect_folder_role(label_ids),
        sender=sanitize_header_value(hmap.get("from", ""), max_len=320),
        recipients=_parse_address_list(hmap.get("to", "")),
        cc=_parse_address_list(hmap.get("cc", "")),
        subject=sanitize_header_value(hmap.get("subject", "(No subject)"), max_len=512),
        sent_at=_parse_email_date(hmap.get("date", ""), raw_msg.get("internalDate")),
        has_attachments=bool(attachments),
        attachment_names=[a.filename for a in attachments],
        labels=label_ids,
        in_reply_to=sanitize_header_value(hmap.get("in-reply-to", ""), max_len=255) or None,
        references=refs[:20],
        rfc_message_id=sanitize_header_value(hmap.get("message-id", ""), max_len=255) or None,
        is_bulk_or_list=is_bulk,
        # Transient snippet strictly for Stage 2 screening — NEVER persisted to DB or logs!
        transient_snippet=str(raw_msg.get("snippet") or "")[:400],
    )


def build_gmail_search_query(search_filter: SearchFilter) -> str:
    """
    Translate structured internal SearchFilter into a native Gmail query string.
    Archived mail is INCLUDED by default (no `in:inbox` restriction).
    Spam and Trash are EXCLUDED unless `include_spam_trash=True`.
    """
    parts: list[str] = []
    if search_filter.query and search_filter.query.strip():
        parts.append(search_filter.query.strip())
    if search_filter.sender and search_filter.sender.strip():
        parts.append(f"from:{search_filter.sender.strip()}")
    if search_filter.recipient and search_filter.recipient.strip():
        parts.append(f"to:{search_filter.recipient.strip()}")
    if search_filter.date_from and search_filter.date_from.strip():
        parts.append(f"after:{search_filter.date_from.strip().replace('-', '/')}")
    if search_filter.date_to and search_filter.date_to.strip():
        # Gmail `before:` is exclusive, so bump by 1 day if valid YYYY-MM-DD
        raw_to = search_filter.date_to.strip()
        try:
            dt_to = datetime.strptime(raw_to, "%Y-%m-%d") + timedelta(days=1)
            parts.append(f"before:{dt_to.strftime('%Y/%m/%d')}")
        except ValueError:
            parts.append(f"before:{raw_to.replace('-', '/')}")
    if search_filter.folder_role:
        role = search_filter.folder_role.strip().lower()
        if role == "sent":
            parts.append("in:sent")
        elif role == "inbox":
            parts.append("in:inbox")
        elif role == "draft":
            parts.append("in:draft")
        elif role == "spam":
            parts.append("in:spam")
        elif role == "trash":
            parts.append("in:trash")
    else:
        if not search_filter.include_sent:
            parts.append("-in:sent")

    if search_filter.include_spam_trash:
        parts.append("in:anywhere")
    elif search_filter.folder_role not in ("spam", "trash"):
        parts.append("-in:spam -in:trash")

    return " ".join(parts).strip()


def _validate_gmail_url(url: str) -> None:
    parsed = urllib.parse.urlparse(url)
    host = (parsed.hostname or "").lower()
    if parsed.scheme.lower() != "https" or host not in ALLOWED_GMAIL_HOSTS:
        raise ProviderUnavailableError(f"Disallowed Gmail endpoint host: {host}")


class GmailAdapter(EmailProviderAdapter):
    """Gmail REST API v1 implementation of the 7-operation EmailProviderAdapter."""

    provider_name = "gmail"

    def __init__(
        self,
        *,
        client_id: Optional[str] = None,
        client_secret: Optional[str] = None,
        redirect_uri: Optional[str] = None,
        timeout_seconds: float = 15.0,
        http_client: Optional[httpx.AsyncClient] = None,
    ) -> None:
        self._client_id = client_id if client_id is not None else os.getenv("GOOGLE_OAUTH_CLIENT_ID", "").strip()
        self._client_secret = (
            client_secret if client_secret is not None else os.getenv("GOOGLE_OAUTH_CLIENT_SECRET", "").strip()
        )
        self._redirect_uri = (
            redirect_uri
            if redirect_uri is not None
            else os.getenv("GMAIL_REDIRECT_URI", "http://localhost:8000/email/oauth/callback").strip()
        )
        self._timeout = timeout_seconds
        self._http_client = http_client

    def is_configured(self) -> tuple[bool, list[str]]:
        missing: list[str] = []
        if not self._client_id:
            missing.append("GOOGLE_OAUTH_CLIENT_ID")
        if not self._client_secret:
            missing.append("GOOGLE_OAUTH_CLIENT_SECRET")
        if not self._redirect_uri:
            missing.append("GMAIL_REDIRECT_URI")
        return (len(missing) == 0, missing)

    def _require_configured(self) -> None:
        ok, missing = self.is_configured()
        if not ok:
            raise ProviderConfigError(
                f"Gmail OAuth is not configured. Missing environment variable(s): {', '.join(missing)}"
            )

    def build_auth_url(self, *, state: str, include_compose: bool = True) -> str:
        self._require_configured()
        scopes = GMAIL_COMPOSE_SCOPES if include_compose else GMAIL_READ_SCOPES
        params = {
            "client_id": self._client_id,
            "redirect_uri": self._redirect_uri,
            "response_type": "code",
            "scope": " ".join(scopes),
            "access_type": "offline",
            "include_granted_scopes": "true",
            "prompt": "consent",
            "state": state,
        }
        return f"{GOOGLE_AUTH_URL}?{urllib.parse.urlencode(params)}"

    async def _request(
        self,
        method: str,
        url: str,
        *,
        tokens: Optional[dict] = None,
        params: Optional[list[tuple[str, str]] | dict[str, Any]] = None,
        json_body: Optional[dict[str, Any]] = None,
        form_data: Optional[dict[str, str]] = None,
        not_found_as_cursor_expired: bool = False,
    ) -> dict[str, Any]:
        _validate_gmail_url(url)
        headers: dict[str, str] = {"Accept": "application/json"}
        if tokens and tokens.get("access_token"):
            headers["Authorization"] = f"Bearer {tokens['access_token']}"

        close_client = False
        client = self._http_client
        if client is None:
            client = httpx.AsyncClient(timeout=self._timeout)
            close_client = True
        try:
            resp = await client.request(
                method,
                url,
                headers=headers,
                params=params,
                json=json_body,
                data=form_data,
            )
        except httpx.HTTPError as exc:
            raise ProviderUnavailableError(sanitize_log_error(str(exc))) from exc
        finally:
            if close_client:
                await client.aclose()

        if resp.status_code == 401:
            raise ProviderAccessRevokedError("Gmail access token expired or revoked.")
        if resp.status_code == 403:
            raise ProviderAccessRevokedError("Gmail permission denied or scope revoked.")
        if resp.status_code == 404:
            if not_found_as_cursor_expired:
                raise ProviderCursorExpiredError("Gmail history cursor expired.")
            raise ProviderNotFoundError("Requested Gmail resource was not found.")
        if resp.status_code >= 400:
            raise ProviderUnavailableError(
                sanitize_log_error(f"Gmail API error HTTP {resp.status_code}")
            )
        if not resp.content:
            return {}
        return resp.json()

    async def exchange_code(self, code: str) -> AuthTokens:
        self._require_configured()
        token_data = await self._request(
            "POST",
            GOOGLE_TOKEN_URL,
            form_data={
                "code": code,
                "client_id": self._client_id,
                "client_secret": self._client_secret,
                "redirect_uri": self._redirect_uri,
                "grant_type": "authorization_code",
            },
        )
        access_token = str(token_data.get("access_token") or "")
        refresh_token = token_data.get("refresh_token")
        expires_in = int(token_data.get("expires_in") or 3600)
        expires_at = datetime.now(timezone.utc).replace(tzinfo=None) + timedelta(seconds=expires_in)
        raw_scope = str(token_data.get("scope") or "")
        scopes = [s for s in raw_scope.split() if s]

        profile = await self._request(
            "GET",
            GOOGLE_USERINFO_URL,
            tokens={"access_token": access_token},
        )
        return AuthTokens(
            access_token=access_token,
            refresh_token=str(refresh_token) if refresh_token else None,
            expires_at=expires_at,
            scopes=scopes,
            account_email=str(profile.get("email") or "").lower(),
            display_name=str(profile.get("name") or "") or None,
        )

    async def refresh_tokens(self, tokens: dict) -> AuthTokens:
        self._require_configured()
        refresh_tok = tokens.get("refresh_token")
        if not refresh_tok:
            raise ProviderAccessRevokedError("No refresh token available; please reconnect Gmail.")
        data = await self._request(
            "POST",
            GOOGLE_TOKEN_URL,
            form_data={
                "refresh_token": str(refresh_tok),
                "client_id": self._client_id,
                "client_secret": self._client_secret,
                "grant_type": "refresh_token",
            },
        )
        expires_in = int(data.get("expires_in") or 3600)
        raw_scope = str(data.get("scope") or "")
        return AuthTokens(
            access_token=str(data.get("access_token") or ""),
            refresh_token=str(data.get("refresh_token") or refresh_tok),
            expires_at=datetime.now(timezone.utc).replace(tzinfo=None) + timedelta(seconds=expires_in),
            scopes=[s for s in raw_scope.split() if s] or list(tokens.get("scopes") or []),
            account_email=str(tokens.get("account_email") or ""),
            display_name=tokens.get("display_name"),
        )

    async def revoke_tokens(self, tokens: dict) -> None:
        tok = tokens.get("refresh_token") or tokens.get("access_token")
        if not tok:
            return
        try:
            await self._request("POST", GOOGLE_REVOKE_URL, form_data={"token": str(tok)})
        except Exception as exc:
            logger.warning("Best-effort Gmail token revoke failed: %s", sanitize_log_error(str(exc)))

    async def get_message_metadata(
        self,
        tokens: dict,
        external_message_id: str,
    ) -> NormalizedMessageMeta:
        params: list[tuple[str, str]] = [("format", "metadata")]
        for hdr in _METADATA_HEADERS:
            params.append(("metadataHeaders", hdr))
        raw = await self._request(
            "GET",
            f"{GMAIL_API_BASE}/messages/{urllib.parse.quote(external_message_id, safe='')}",
            tokens=tokens,
            params=params,
        )
        return _normalize_gmail_metadata(raw)

    async def get_message_original(
        self,
        tokens: dict,
        external_message_id: str,
    ) -> NormalizedOriginalMessage:
        raw = await self._request(
            "GET",
            f"{GMAIL_API_BASE}/messages/{urllib.parse.quote(external_message_id, safe='')}",
            tokens=tokens,
            params={"format": "full"},
        )
        meta = _normalize_gmail_metadata(raw)
        payload = raw.get("payload") or {}
        body_text, body_source = _extract_body_from_payload(payload)
        attachments = _extract_attachments_from_payload(payload)
        return NormalizedOriginalMessage(
            meta=meta,
            body_text=body_text,
            body_source=body_source,
            attachments=attachments,
            source_status="available",
        )

    async def search_messages(
        self,
        tokens: dict,
        search_filter: SearchFilter,
    ) -> list[NormalizedMessageMeta]:
        q = build_gmail_search_query(search_filter)
        limit = max(1, min(100, int(search_filter.limit or 20)))
        params: dict[str, Any] = {"maxResults": limit}
        if q:
            params["q"] = q
        data = await self._request("GET", f"{GMAIL_API_BASE}/messages", tokens=tokens, params=params)
        stubs = data.get("messages") or []
        results: list[NormalizedMessageMeta] = []
        for stub in stubs[:limit]:
            mid = str(stub.get("id") or "")
            if not mid:
                continue
            try:
                results.append(await self.get_message_metadata(tokens, mid))
            except ProviderNotFoundError:
                continue
        return results

    async def get_sent_metadata(
        self,
        tokens: dict,
        *,
        days: int = 30,
        limit: int = 50,
    ) -> list[NormalizedMessageMeta]:
        date_from = (datetime.now(timezone.utc) - timedelta(days=max(1, days))).strftime("%Y-%m-%d")
        return await self.search_messages(
            tokens,
            SearchFilter(
                folder_role="sent",
                date_from=date_from,
                include_sent=True,
                include_spam_trash=False,
                limit=limit,
            ),
        )

    async def sync_incremental(
        self,
        tokens: dict,
        sync_cursor: Optional[str],
        *,
        history_window_days: int = 30,
        max_results: int = 100,
    ) -> SyncResult:
        if not sync_cursor:
            # Initial bounded metadata window (inbox + Sent)
            profile = await self._request("GET", f"{GMAIL_API_BASE}/profile", tokens=tokens)
            history_id = str(profile.get("historyId") or "") or None
            date_from = (
                datetime.now(timezone.utc) - timedelta(days=max(1, int(history_window_days)))
            ).strftime("%Y-%m-%d")
            inbox_msgs = await self.search_messages(
                tokens,
                SearchFilter(
                    folder_role="inbox",
                    date_from=date_from,
                    include_sent=False,
                    include_spam_trash=False,
                    limit=max(1, min(100, max_results)),
                ),
            )
            sent_msgs = await self.get_sent_metadata(
                tokens,
                days=history_window_days,
                limit=max(1, min(50, max_results)),
            )
            seen: set[str] = set()
            merged: list[NormalizedMessageMeta] = []
            for m in [*inbox_msgs, *sent_msgs]:
                if m.external_message_id not in seen:
                    seen.add(m.external_message_id)
                    merged.append(m)
            return SyncResult(
                messages=merged,
                deleted_message_ids=[],
                next_cursor=history_id,
                is_initial_sync=True,
            )

        # Incremental sync using Gmail History API
        added_ids: list[str] = []
        deleted_ids: list[str] = []
        page_token: Optional[str] = None
        latest_history_id: Optional[str] = sync_cursor

        while True:
            params: list[tuple[str, str]] = [
                ("startHistoryId", str(sync_cursor)),
                ("historyTypes", "messageAdded"),
                ("historyTypes", "messageDeleted"),
                ("maxResults", str(min(100, max_results))),
            ]
            if page_token:
                params.append(("pageToken", page_token))
            data = await self._request(
                "GET",
                f"{GMAIL_API_BASE}/history",
                tokens=tokens,
                params=params,
                not_found_as_cursor_expired=True,
            )
            if data.get("historyId"):
                latest_history_id = str(data["historyId"])
            for record in data.get("history") or []:
                for item in record.get("messagesAdded") or []:
                    msg = item.get("message") or {}
                    mid = str(msg.get("id") or "")
                    if mid and mid not in added_ids:
                        added_ids.append(mid)
                for item in record.get("messagesDeleted") or []:
                    msg = item.get("message") or {}
                    mid = str(msg.get("id") or "")
                    if mid and mid not in deleted_ids:
                        deleted_ids.append(mid)
            page_token = data.get("nextPageToken")
            if not page_token or len(added_ids) >= max_results:
                break

        fetched_meta: list[NormalizedMessageMeta] = []
        deleted_set = set(deleted_ids)
        for mid in added_ids[:max_results]:
            if mid in deleted_set:
                continue
            try:
                fetched_meta.append(await self.get_message_metadata(tokens, mid))
            except ProviderNotFoundError:
                deleted_ids.append(mid)
        return SyncResult(
            messages=fetched_meta,
            deleted_message_ids=list(dict.fromkeys(deleted_ids)),
            next_cursor=latest_history_id,
            is_initial_sync=False,
        )

    @staticmethod
    def _build_raw_rfc2822(draft: DraftRequest) -> str:
        msg = EmailMessage()
        msg["To"] = ", ".join(sanitize_header_value(a, 255) for a in draft.to if a.strip())
        if draft.cc:
            msg["Cc"] = ", ".join(sanitize_header_value(a, 255) for a in draft.cc if a.strip())
        if draft.bcc:
            msg["Bcc"] = ", ".join(sanitize_header_value(a, 255) for a in draft.bcc if a.strip())
        msg["Subject"] = sanitize_header_value(draft.subject, 512)
        if draft.in_reply_to:
            msg["In-Reply-To"] = sanitize_header_value(draft.in_reply_to, 255)
        if draft.references:
            msg["References"] = sanitize_header_value(draft.references, 512)
        if draft.client_message_id:
            msg["Message-ID"] = sanitize_header_value(draft.client_message_id, 255)
        msg.set_content(draft.body or "")
        return base64.urlsafe_b64encode(msg.as_bytes()).decode("ascii")

    async def save_draft(self, tokens: dict, draft: DraftRequest) -> dict:
        raw_b64 = self._build_raw_rfc2822(draft)
        message_obj: dict[str, Any] = {"raw": raw_b64}
        if draft.external_thread_id:
            message_obj["threadId"] = draft.external_thread_id
        body = {"message": message_obj}
        if draft.provider_draft_id:
            res = await self._request(
                "PUT",
                f"{GMAIL_API_BASE}/drafts/{urllib.parse.quote(draft.provider_draft_id, safe='')}",
                tokens=tokens,
                json_body=body,
            )
        else:
            res = await self._request(
                "POST",
                f"{GMAIL_API_BASE}/drafts",
                tokens=tokens,
                json_body=body,
            )
        return {
            "provider_draft_id": str(res.get("id") or ""),
            "external_message_id": str((res.get("message") or {}).get("id") or ""),
            "external_thread_id": str((res.get("message") or {}).get("threadId") or ""),
        }

    async def send_message(self, tokens: dict, draft: DraftRequest) -> dict:
        if draft.provider_draft_id:
            res = await self._request(
                "POST",
                f"{GMAIL_API_BASE}/drafts/send",
                tokens=tokens,
                json_body={"id": draft.provider_draft_id},
            )
        else:
            raw_b64 = self._build_raw_rfc2822(draft)
            payload: dict[str, Any] = {"raw": raw_b64}
            if draft.external_thread_id:
                payload["threadId"] = draft.external_thread_id
            res = await self._request(
                "POST",
                f"{GMAIL_API_BASE}/messages/send",
                tokens=tokens,
                json_body=payload,
            )
        return {
            "external_message_id": str(res.get("id") or ""),
            "external_thread_id": str(res.get("threadId") or ""),
        }


def get_provider_adapter(provider: str = "gmail") -> EmailProviderAdapter:
    """Factory returning the appropriate provider adapter (v1: Gmail)."""
    clean = (provider or "gmail").strip().lower()
    if clean == "gmail":
        return GmailAdapter()
    raise ProviderConfigError(
        f"Email provider '{clean}' is not supported yet (Phase 5 enhancement). Currently supported: gmail."
    )
