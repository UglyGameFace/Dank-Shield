"""Provider verification result payload handling (Didit / Shufti Pro).

The verify site queues a ``record_provider_verification_result`` bot command
after a provider webhook. This module is the bot-side privacy seam for that
command: it sanitizes the payload down to a strict allowlist, decides whether
the result unlocks the member, and builds the member-event metadata. Anything
not on the allowlist — document numbers, names, dates of birth, image URLs,
or any other field a provider payload might smuggle in — is dropped here and
must never be persisted or posted.

Pure helpers only (no Discord / Supabase access) so they stay unit-testable.
"""

from __future__ import annotations

from typing import Any, Dict, Optional

# The ONLY payload keys the worker reads from a provider result command.
PROVIDER_RESULT_PAYLOAD_KEYS = (
    "ticket_id",
    "channel_id",
    "user_id",
    "provider",
    "session_ref",
    "result",
    "over_21",
    "decline_category",
    "decided_at",
    "source",
)

PROVIDERS = ("didit", "shufti")

PROVIDER_DISPLAY_NAMES = {
    "didit": "Didit",
    "shufti": "Shufti Pro",
}

DECLINE_CATEGORIES = (
    "under_21",
    "document_expired",
    "document_unreadable",
    "face_mismatch",
    "liveness_failed",
    "aml_or_other",
    # The provider declined and sent no reason code at all. Distinct from
    # "unknown" (a code was sent but does not map to a known category).
    "provider_no_reason",
    "unknown",
)

# Posted verbatim when a member chooses the staff appeal. The appeal is the
# ONE disclosed exception to the provider flow: a human reviews a redacted
# ID in the private ticket, only to confirm 21+.
APPEAL_DISCLOSURE_TEXT = (
    "🙋 **Staff appeal — the exception, in plain terms**\n\n"
    "You chose to appeal. An appeal means a staff member will ask you for a "
    "**redacted** ID image here in this private ticket — this is the only "
    "part of verification where a person sees an ID, and it only happens "
    "because you pressed Appeal.\n\n"
    "**Cover:** your ID number, your address, and the barcode.\n"
    "**Leave visible:** your photo, your name, your date of birth, and the "
    "expiration date.\n\n"
    "Staff look only to confirm the date of birth shows you are 21 or older. "
    "Nothing else is checked or recorded beyond the pass/fail result."
)


def _clean_str(value: Any) -> str:
    try:
        return str(value or "").strip()
    except Exception:
        return ""


def sanitize_provider_result_payload(payload: Any) -> Dict[str, Any]:
    """Return a dict with ONLY the allowlisted provider-result keys.

    String fields are trimmed; ``provider`` is constrained to the known
    providers; ``result`` to approved/declined/other; ``decline_category``
    to the coarse enum; ``over_21`` is kept only when it is a real boolean.
    Every other key is dropped, whatever it contains.
    """
    src = payload if isinstance(payload, dict) else {}

    provider = _clean_str(src.get("provider")).lower()
    if provider not in PROVIDERS:
        provider = ""

    result = _clean_str(src.get("result")).lower()
    if result not in {"approved", "declined"}:
        result = "other" if result else ""

    decline_category = _clean_str(src.get("decline_category")).lower()
    if decline_category not in DECLINE_CATEGORIES:
        decline_category = "unknown" if result == "declined" else None

    over_21 = src.get("over_21")
    if not isinstance(over_21, bool):
        over_21 = None

    return {
        "ticket_id": _clean_str(src.get("ticket_id")) or None,
        "channel_id": _clean_str(src.get("channel_id")) or None,
        "user_id": _clean_str(src.get("user_id")) or None,
        "provider": provider or None,
        "session_ref": _clean_str(src.get("session_ref")) or None,
        "result": result or None,
        "over_21": over_21,
        "decline_category": decline_category,
        "decided_at": _clean_str(src.get("decided_at")) or None,
        "source": _clean_str(src.get("source")) or None,
    }


def provider_result_should_unlock(clean: Dict[str, Any]) -> bool:
    """A provider result unlocks ONLY on an explicit approved + over_21 True.

    Declines, under-21 results, in-review/other results, and malformed
    payloads never unlock.
    """
    if not isinstance(clean, dict):
        return False
    return clean.get("result") == "approved" and clean.get("over_21") is True


def is_duplicate_result(service_result: Any) -> bool:
    """True when the approval core refused because the decision is final.

    Used by the worker to treat repeat deliveries of the same provider
    result as an idempotent success (no role re-apply, no second panel).
    """
    if not isinstance(service_result, dict):
        return False
    return bool(
        service_result.get("already_finalized") or service_result.get("already_verified")
    )


def build_provider_result_event_metadata(clean: Dict[str, Any]) -> Dict[str, Any]:
    """Member-event metadata for a provider result — allowlisted fields only."""
    return {
        "provider": clean.get("provider"),
        "session_ref": clean.get("session_ref"),
        "result": clean.get("result"),
        "over_21": clean.get("over_21"),
        "decline_category": clean.get("decline_category"),
        "decided_at": clean.get("decided_at"),
        "ticket_id": clean.get("ticket_id"),
        "channel_id": clean.get("channel_id"),
        "source": "provider_webhook",
    }


def provider_display_name(provider: Optional[str]) -> str:
    return PROVIDER_DISPLAY_NAMES.get(_clean_str(provider).lower(), "the provider")
