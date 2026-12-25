"""
Amica — Lightweight Provider-Agnostic Email Adapter Interface
Defines exactly the 7 operations required by the v2.1 plan so Gmail (v1)
and future providers (Outlook / Microsoft Graph, IMAP) share the same core pipeline.
"""

from __future__ import annotations

from abc import ABC, abstractmethod
from dataclasses import dataclass, field
from datetime import datetime
from typing import Optional


class EmailProviderError(RuntimeError):
    """Base error for email provider adapter operations."""


class ProviderConfigError(EmailProviderError):
    """Raised when provider OAuth credentials or redirect configuration are missing."""


class ProviderAccessRevokedError(EmailProviderError):
    """Raised when provider tokens are revoked, invalid, or lack required scopes."""


class ProviderNotFoundError(EmailProviderError):
    """Raised when a requested original message or draft no longer exists."""


class ProviderCursorExpiredError(EmailProviderError):
    """Raised when an incremental sync cursor (e.g., Gmail historyId) has expired."""


class ProviderUnavailableError(EmailProviderError):
    """Raised when the provider API cannot be reached or returns a transient error."""


@dataclass
class AuthTokens:
    access_token: str
    refresh_token: Optional[str] = None
    expires_at: Optional[datetime] = None
    scopes: list[str] = field(default_factory=list)
    account_email: str = ""
    display_name: Optional[str] = None


@dataclass
class NormalizedMessageMeta:
    """Minimal normalized metadata. `transient_snippet` is ephemeral and MUST NOT be persisted."""

    provider: str
    external_message_id: str
    external_thread_id: str
    folder_role: str = "inbox"
    sender: str = ""
    recipients: list[str] = field(default_factory=list)
    cc: list[str] = field(default_factory=list)
    subject: str = ""
    sent_at: Optional[datetime] = None
    has_attachments: bool = False
    attachment_names: list[str] = field(default_factory=list)
    labels: list[str] = field(default_factory=list)
    in_reply_to: Optional[str] = None
    references: list[str] = field(default_factory=list)
    rfc_message_id: Optional[str] = None
    is_bulk_or_list: bool = False
    transient_snippet: str = ""  # Ephemeral for Stage 2 screening only — NEVER persisted


@dataclass
class AttachmentIndicator:
    filename: str
    mime_type: str
    size_bytes: int = 0
    inspected: bool = False


@dataclass
class NormalizedOriginalMessage:
    """Full original message fetched on demand from the authoritative provider."""

    meta: NormalizedMessageMeta
    body_text: str
    body_source: str = "text/plain"
    attachments: list[AttachmentIndicator] = field(default_factory=list)
    source_status: str = "available"


@dataclass
class SearchFilter:
    """Provider-neutral structured search filters."""

    query: Optional[str] = None
    sender: Optional[str] = None
    recipient: Optional[str] = None
    date_from: Optional[str] = None  # YYYY-MM-DD
    date_to: Optional[str] = None    # YYYY-MM-DD
    include_sent: bool = True
    include_spam_trash: bool = False
    folder_role: Optional[str] = None
    limit: int = 20


@dataclass
class SyncResult:
    """Incremental sync result returning metadata batch and next opaque sync cursor."""

    messages: list[NormalizedMessageMeta] = field(default_factory=list)
    deleted_message_ids: list[str] = field(default_factory=list)
    next_cursor: Optional[str] = None
    is_initial_sync: bool = False


@dataclass
class DraftRequest:
    """Outbound draft or send payload."""

    to: list[str]
    subject: str
    body: str
    cc: list[str] = field(default_factory=list)
    bcc: list[str] = field(default_factory=list)
    external_thread_id: Optional[str] = None
    in_reply_to: Optional[str] = None
    references: Optional[str] = None
    provider_draft_id: Optional[str] = None
    client_message_id: Optional[str] = None


class EmailProviderAdapter(ABC):
    """Lightweight 7-operation provider-agnostic interface."""

    provider_name: str = "generic"

    # 1. Account authorization & credential lifecycle
    @abstractmethod
    def is_configured(self) -> tuple[bool, list[str]]:
        """Return (configured, missing_env_var_names)."""

    @abstractmethod
    def build_auth_url(self, *, state: str, include_compose: bool = True) -> str:
        """Build provider OAuth consent URL with least-privilege scopes."""

    @abstractmethod
    async def exchange_code(self, code: str) -> AuthTokens:
        """Exchange authorization code for tokens and account profile."""

    @abstractmethod
    async def refresh_tokens(self, tokens: dict) -> AuthTokens:
        """Refresh expired access token using stored refresh token."""

    @abstractmethod
    async def revoke_tokens(self, tokens: dict) -> None:
        """Best-effort revoke tokens upon account disconnect."""

    # 2. Message metadata retrieval
    @abstractmethod
    async def get_message_metadata(
        self,
        tokens: dict,
        external_message_id: str,
    ) -> NormalizedMessageMeta:
        """Fetch minimal metadata + transient screening snippet for one message."""

    # 3. Original message retrieval (on demand)
    @abstractmethod
    async def get_message_original(
        self,
        tokens: dict,
        external_message_id: str,
    ) -> NormalizedOriginalMessage:
        """Fetch full original content and attachment indicators on demand."""

    # 4. Structured search (translates internal filters to native provider query)
    @abstractmethod
    async def search_messages(
        self,
        tokens: dict,
        search_filter: SearchFilter,
    ) -> list[NormalizedMessageMeta]:
        """Search mailbox on the provider side, returning normalized minimal metadata."""

    # 5. Incremental sync using opaque cursor
    @abstractmethod
    async def sync_incremental(
        self,
        tokens: dict,
        sync_cursor: Optional[str],
        *,
        history_window_days: int = 30,
        max_results: int = 100,
    ) -> SyncResult:
        """Detect newly arrived inbox/Sent messages since `sync_cursor`."""

    # 6. Sent-mail metadata retrieval
    @abstractmethod
    async def get_sent_metadata(
        self,
        tokens: dict,
        *,
        days: int = 30,
        limit: int = 50,
    ) -> list[NormalizedMessageMeta]:
        """Fetch Sent-mail metadata for external-reply detection and outgoing commitments."""

    # 7. Draft & send (always gated by application-level user confirmation for send)
    @abstractmethod
    async def save_draft(self, tokens: dict, draft: DraftRequest) -> dict:
        """Save or update a draft in the connected provider."""

    @abstractmethod
    async def send_message(self, tokens: dict, draft: DraftRequest) -> dict:
        """Send an explicitly confirmed message or draft via the connected provider."""
