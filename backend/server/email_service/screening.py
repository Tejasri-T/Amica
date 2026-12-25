"""
Amica — Stage 2 Zero-LLM Rule-Based Email Screening
Evaluates normalized provider metadata AND transient `preview_snippet` without
invoking an LLM.
Core Guarantees:
- High-recall / correctness over efficiency: borderline or ambiguous messages
  escalate to Stage 3 rather than being discarded.
- No single signal (automated sender, no-reply, CATEGORY_PROMOTIONS) can discard
  an email if subject or transient snippet contains a relevance cue.
- `transient_snippet` is read in memory ONLY and NEVER returned for persistence.
- Zero permanent exclusions: skipped emails remain searchable and analyzable on demand.
"""

from __future__ import annotations

import re
from dataclasses import dataclass, field

from .provider import NormalizedMessageMeta

# High-signal cues in subject or transient preview snippet that ALWAYS escalate
_HIGH_SIGNAL_CUE_RE = re.compile(
    r"\b("
    r"interview|recruiter|hiring|offer\s+letter|assessment|shortlisted|application\s+status|"
    r"deadline|due\s+date|due\s+tomorrow|due\s+today|overdue|submit\s+by|submission|"
    r"urgent|asap|action\s+required|time[- ]sensitive|immediate\s+attention|final\s+notice|"
    r"reschedul(?:e|ed|ing)|cancelled|canceled|postponed|meeting\s+invite|confirmed\s+for|"
    r"invoice|receipt|payment\s+due|bill\s+due|billing|refund|order\s+confirm|shipped|"
    r"contract|agreement|signature|docusign|approval|approve\s+required|please\s+review|"
    r"please\s+reply|please\s+confirm|can\s+you|could\s+you|follow\s+up|waiting\s+for|"
    r"flight|itinerary|boarding|reservation|appointment|doctor|clinic|lab\s+result|"
    r"security\s+alert|password\s+reset|verification\s+code|suspicious\s+sign[- ]in|"
    r"exam|grade|thesis|assignment|professor|faculty|advisor|scholarship"
    r")\b",
    re.IGNORECASE,
)

# Clear marketing / bulk noise indicators (only effective when NO high-signal cue exists)
_MARKETING_SUBJECT_RE = re.compile(
    r"\b("
    r"\d+%\s*off|flash\s+sale|mega\s+sale|limited[- ]time\s+offer|shop\s+now|buy\s+now|"
    r"promo\s+code|coupon|black\s+friday|cyber\s+monday|clearance|unsubscribe|"
    r"weekly\s+digest|daily\s+digest|top\s+stories|newsletter|trending\s+now|"
    r"new\s+arrivals|best\s+deals|exclusive\s+discount|free\s+shipping|reward\s+points"
    r")\b",
    re.IGNORECASE,
)

_AUTOMATED_SENDER_RE = re.compile(
    r"\b(no[-_.]?reply|noreply|donotreply|do[-_.]?not[-_.]?reply|mailer[-_.]?daemon|"
    r"newsletter|marketing|promotions|deals|offers|digest|notifications?@)\b",
    re.IGNORECASE,
)

_PROMO_LABELS = frozenset({"CATEGORY_PROMOTIONS", "CATEGORY_SOCIAL", "CATEGORY_FORUMS"})
_SPAM_TRASH_LABELS = frozenset({"SPAM", "TRASH"})


@dataclass(frozen=True)
class ScreeningDecision:
    """Persisted outcome (NO snippet text included)."""

    outcome: str  # 'escalated' | 'skipped_noise' | 'duplicate'
    reason: str
    escalated_cues: list[str] = field(default_factory=list)
    used_transient_snippet: bool = False


def screen_message_metadata(
    meta: NormalizedMessageMeta,
    *,
    is_duplicate: bool = False,
) -> ScreeningDecision:
    """
    Deterministically screen a single email candidate using headers, labels,
    folder role, and transient `preview_snippet`.
    Never persists or embeds snippet text inside `reason`.
    """
    if is_duplicate:
        return ScreeningDecision(
            outcome="duplicate",
            reason="Already seen with unchanged message ID.",
        )

    label_set = {lbl.upper() for lbl in (meta.labels or [])}
    folder = (meta.folder_role or "inbox").lower()

    # Always evaluate Sent mail so external replies & outgoing commitments are tracked (Phase 3)
    if folder == "sent" or "SENT" in label_set:
        return ScreeningDecision(
            outcome="escalated",
            reason="Sent mail escalated for reply tracking and outgoing commitment checks.",
        )

    # Drafts are not proactive incoming candidates
    if folder == "draft" or "DRAFT" in label_set:
        return ScreeningDecision(
            outcome="skipped_noise",
            reason="Draft message skipped from proactive incoming screening.",
        )

    # Spam/Trash skipped proactively (still searchable on explicit user request)
    if folder in ("spam", "trash") or (label_set & _SPAM_TRASH_LABELS):
        return ScreeningDecision(
            outcome="skipped_noise",
            reason="Spam/trash message skipped proactively (still searchable on demand).",
        )

    subject_text = meta.subject or ""
    snippet_text = meta.transient_snippet or ""

    # 1. Check high-signal cues in subject and transient snippet (NO snippet text leaked into reason!)
    subject_hits = [m.group(0).lower() for m in _HIGH_SIGNAL_CUE_RE.finditer(subject_text)]
    snippet_hits = [m.group(0).lower() for m in _HIGH_SIGNAL_CUE_RE.finditer(snippet_text)]
    if subject_hits or snippet_hits:
        all_cues = list(dict.fromkeys([*subject_hits, *snippet_hits]))[:5]
        where = "subject" if subject_hits and not snippet_hits else (
            "transient snippet" if snippet_hits and not subject_hits else "subject & transient snippet"
        )
        return ScreeningDecision(
            outcome="escalated",
            reason=f"High-signal relevance cue detected in {where}.",
            escalated_cues=all_cues,
            used_transient_snippet=bool(snippet_hits),
        )

    # 2. Replies / ongoing conversations always escalate independently
    if meta.in_reply_to:
        return ScreeningDecision(
            outcome="escalated",
            reason="Part of an active reply chain (independent per-message evaluation).",
        )

    # 3. Important / Starred provider signals always escalate
    if "IMPORTANT" in label_set or "STARRED" in label_set:
        return ScreeningDecision(
            outcome="escalated",
            reason="Marked important or starred by provider.",
        )

    # 4. Attachments deserve closer inspection (may contain offers, forms, receipts)
    if meta.has_attachments:
        return ScreeningDecision(
            outcome="escalated",
            reason="Message contains attachment indicator(s).",
        )

    # 5. Evaluate noise signals — require corroborating signals rather than single-signal discard
    is_automated = bool(_AUTOMATED_SENDER_RE.search(meta.sender or ""))
    is_promo_label = bool(label_set & _PROMO_LABELS)
    is_marketing_subject = bool(_MARKETING_SUBJECT_RE.search(subject_text))
    is_bulk = bool(meta.is_bulk_or_list)

    noise_signals: list[str] = []
    if is_bulk:
        noise_signals.append("bulk_or_list_header")
    if is_promo_label:
        noise_signals.append("promotional_or_social_label")
    if is_automated:
        noise_signals.append("automated_sender")
    if is_marketing_subject:
        noise_signals.append("marketing_subject")

    # High-confidence noise requires >=2 corroborating noise signals (or explicit marketing subject + bulk/promo)
    if len(noise_signals) >= 2:
        return ScreeningDecision(
            outcome="skipped_noise",
            reason=f"High-confidence noise ({', '.join(noise_signals)}); searchable on demand.",
            used_transient_snippet=bool(snippet_text),
        )

    # Conservative fallback: borderline/uncertain messages ALWAYS escalate
    if noise_signals:
        return ScreeningDecision(
            outcome="escalated",
            reason=f"Borderline ({noise_signals[0]} only); escalated conservatively.",
            used_transient_snippet=bool(snippet_text),
        )

    return ScreeningDecision(
        outcome="escalated",
        reason="Direct or unclassified message escalated for analysis.",
        used_transient_snippet=bool(snippet_text),
    )
