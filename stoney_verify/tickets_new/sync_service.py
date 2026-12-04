from __future__ import annotations

import re
from datetime import datetime, timezone
from typing import Any, Dict, List, Optional, Set, Tuple

import discord

from ..globals import TICKET_CATEGORY_ID, TRANSCRIPTS_CHANNEL_ID, now_utc
from .repository import (
    get_ticket_by_any_channel_id,
    insert_ticket,
    safe_optional_update_by_channel_id,
    update_ticket_by_channel_id,
)
from .topic_policy import is_public_ticket_topic
from .service import (
    _extract_ticket_number_from_name,
    _parse_owner_id_from_topic,
    _parse_ticket_number_from_topic,
    _safe_str,
    _title_for_ticket,
)

OPEN_STATUS = "open"
CLAIMED_STATUS = "claimed"
CLOSED_STATUS = "closed"
DELETED_STATUS = "deleted"

VALID_STATUSES = {OPEN_STATUS, CLAIMED_STATUS, CLOSED_STATUS, DELETED_STATUS}
VALID_PRIORITIES = {"low", "medium", "high", "urgent"}

TICKET_NAME_RE = re.compile(r"^(ticket|closed)-(\d+)$", re.I)
TOPIC_CATEGORY_RE = re.compile(r"(?:^|;)category=([^;]+)(?:;|$)", re.I)
TOPIC_GHOST_RE = re.compile(r"(?:^|;)ghost\s*=\s*(true|false|1|0|yes|no)(?:;|$)", re.I)


def _sync_debug(msg: str) -> None:
    try:
        print(f"🧩 ticket_sync {msg}")
    except Exception:
        pass


def _utc_iso(dt: Optional[datetime]) -> Optional[str]:
    if dt is None:
        return None
    try:
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=timezone.utc)
        return dt.astimezone(timezone.utc).isoformat()
    except Exception:
        try:
            return dt.isoformat()
        except Exception:
            return None


def _parse_iso(value: Any) -> Optional[datetime]:
    try:
        raw = str(value or "").strip()
        if not raw:
            return None
        raw = raw.replace("Z", "+00:00")
        parsed = datetime.fromisoformat(raw)
        if parsed.tzinfo is None:
            parsed = parsed.replace(tzinfo=timezone.utc)
        return parsed.astimezone(timezone.utc)
    except Exception:
        return None


def _safe_topic(channel: discord.TextChannel) -> str:
    try:
        return str(channel.topic or "")
    except Exception:
        return ""


def _safe_bool(value: Any, default: bool = False) -> bool:
    try:
        if isinstance(value, bool):
            return value
        text = str(value).strip().lower()
        if text in {"1", "true", "yes", "y", "on"}:
            return True
        if text in {"0", "false", "no", "n", "off"}:
            return False
        return default
    except Exception:
        return default


def _safe_int(value: Any, default: int = 0) -> int:
    try:
        return int(str(value).strip())
    except Exception:
        return default


def _normalize_status(value: Any, default: str = OPEN_STATUS) -> str:
    try:
        text = str(value or "").strip().lower()
        if text in VALID_STATUSES:
            return text
        if text in {"active", "reopened"}:
            return OPEN_STATUS
    except Exception:
        pass
    return default


def _normalize_priority(value: Any, default: str = "medium") -> str:
    try:
        text = str(value or "").strip().lower()
        if text in VALID_PRIORITIES:
            return text
    except Exception:
        pass
    return default


def _prefer_newer_iso(a: Any, b: Any) -> Optional[str]:
    da = _parse_iso(a)
    db = _parse_iso(b)

    if da and db:
        return _utc_iso(max(da, db))
    if da:
        return _utc_iso(da)
    if db:
        return _utc_iso(db)
    return None


def _ticket_archive_category_id() -> int:
    for key in (
        "TICKET_ARCHIVE_CATEGORY_ID",
        "TICKET_ARCHIVED_CATEGORY_ID",
        "ARCHIVED_TICKET_CATEGORY_ID",
        "ARCHIVE_TICKET_CATEGORY_ID",
    ):
        try:
            value = int(globals().get(key, 0) or 0)
            if value > 0:
                return value
        except Exception:
            continue
    return 0


def _looks_like_archive_category_name(name: str) -> bool:
    text = str(name or "").strip().lower()
    if not text:
        return False

    markers = (
        "archive",
        "archived",
        "ticket archive",
        "tickets archive",
        "archived tickets",
        "closed tickets",
    )
    return any(marker in text for marker in markers)


def _resolve_archive_category(guild: discord.Guild) -> Optional[discord.CategoryChannel]:
    explicit_id = _ticket_archive_category_id()
    if explicit_id > 0:
        try:
            ch = guild.get_channel(int(explicit_id))
            if isinstance(ch, discord.CategoryChannel):
                return ch
        except Exception:
            pass

    try:
        for category in guild.categories:
            if _looks_like_archive_category_name(category.name):
                return category
    except Exception:
        pass

    return None


def _channel_in_archive_category(channel: discord.TextChannel) -> bool:
    try:
        category = channel.category
        if not isinstance(category, discord.CategoryChannel):
            return False

        explicit_archive = _resolve_archive_category(channel.guild)
        if explicit_archive is not None and int(category.id) == int(explicit_archive.id):
            return True

        return _looks_like_archive_category_name(category.name)
    except Exception:
        return False


def _channel_lifecycle_location(channel: discord.TextChannel) -> str:
    try:
        if _channel_in_archive_category(channel):
            return f"archive:{channel.category.name if channel.category else 'unknown'}"
        if channel.category is not None:
            return f"category:{channel.category.name}"
    except Exception:
        pass
    return "uncategorized"


def _guess_category_from_channel(channel: discord.TextChannel) -> str:
    topic = _safe_topic(channel)

    match = TOPIC_CATEGORY_RE.search(topic)
    if match:
        value = str(match.group(1)).strip().lower()
        if value:
            return value

    name = str(channel.name or "").strip().lower()

    if "verify" in name:
        return "verification_issue"
    if "support" in name:
        return "support"
    if "appeal" in name:
        return "appeal"
    if "report" in name:
        return "report"
    if "ghost" in name:
        return "ghost"

    return "support"


def _guess_is_ghost(channel: discord.TextChannel) -> bool:
    try:
        topic = _safe_topic(channel)
        m = TOPIC_GHOST_RE.search(topic)
        if m:
            return _safe_bool(m.group(1), False)
    except Exception:
        pass

    try:
        return "ghost" in str(channel.name or "").lower()
    except Exception:
        return False


def _channel_looks_closed(channel: discord.TextChannel) -> bool:
    try:
        return str(channel.name or "").strip().lower().startswith("closed-")
    except Exception:
        return False


def _guess_status_from_channel(channel: discord.TextChannel) -> str:
    if _channel_in_archive_category(channel):
        return CLOSED_STATUS
    if _channel_looks_closed(channel):
        return CLOSED_STATUS
    return OPEN_STATUS


def _guess_priority_from_existing(existing: Optional[Dict[str, Any]]) -> str:
    if not isinstance(existing, dict):
        return "medium"
    return _normalize_priority(existing.get("priority"), "medium")


async def _fetch_recent_messages(
    channel: discord.TextChannel,
    limit: int = 50,
) -> List[discord.Message]:
    rows: List[discord.Message] = []

    try:
        async for msg in channel.history(limit=limit, oldest_first=False):
            rows.append(msg)
    except Exception as e:
        print(f"⚠️ Failed reading recent messages for #{channel.name}: {repr(e)}")

    return rows


def _extract_claimed_staff_id_from_messages(
    messages: List[discord.Message],
) -> Optional[str]:
    """
    Prefer explicit mentions / IDs.
    Avoid trusting bot-authored "claimed" copy as ownership truth.
    """
    for msg in messages:
        try:
            raw_content = str(msg.content or "")
            content = raw_content.lower()
        except Exception:
            raw_content = ""
            content = ""

        # Messages arrive newest first, so the first claim-related notice is
        # the current state. An unclaim notice contains the word "claimed"
        # and mentions the former claimant; treating it as a claim resurrected
        # claimed_by in the DB after every unclaim.
        if "unclaim" in content:
            return None

        if not any(term in content for term in ("claimed", "assigned", "transferred")):
            continue

        try:
            mention_ids = re.findall(r"<@!?(\d+)>", raw_content)
            if mention_ids:
                for mention_id in mention_ids:
                    cleaned = str(mention_id).strip()
                    if cleaned:
                        return cleaned
        except Exception:
            pass

        try:
            explicit_id = re.search(
                r"(?:claimed by|assigned to|transferred to)\D{0,12}(\d{15,22})",
                raw_content,
                re.I,
            )
            if explicit_id:
                return str(explicit_id.group(1)).strip()
        except Exception:
            pass

        try:
            author = getattr(msg, "author", None)
            if author and getattr(author, "id", None) and not getattr(author, "bot", False):
                return str(author.id)
        except Exception:
            pass

    return None


def _extract_initial_message(messages: List[discord.Message]) -> str:
    if not messages:
        return ""

    ordered = list(reversed(messages))
    for msg in ordered:
        try:
            content = str(msg.content or "").strip()
        except Exception:
            content = ""
        if content:
            return content[:4000]

    return ""


def _extract_last_activity(messages: List[discord.Message]) -> Tuple[Optional[str], Optional[str]]:
    if not messages:
        return None, None

    try:
        newest = messages[0]
    except Exception:
        return None, None

    try:
        last_message_id = str(getattr(newest, "id", "") or "").strip() or None
    except Exception:
        last_message_id = None

    try:
        created_at = getattr(newest, "created_at", None)
        last_activity_at = _utc_iso(created_at) if created_at else None
    except Exception:
        last_activity_at = None

    return last_activity_at, last_message_id


def _extract_owner_member(
    guild: discord.Guild,
    channel: discord.TextChannel,
    *,
    existing: Optional[Dict[str, Any]] = None,
) -> Optional[discord.Member]:
    # An existing DB row is authoritative. Never mistake a staff member's
    # channel overwrite for ticket ownership after topic cleanup.
    if isinstance(existing, dict):
        saved_id = existing.get("user_id") or existing.get("owner_id") or existing.get("requester_id")
        if saved_id:
            try:
                return guild.get_member(int(saved_id))
            except (TypeError, ValueError, AttributeError):
                return None
    owner_id = _parse_owner_id_from_topic(channel)
    if owner_id:
        try:
            member = guild.get_member(int(owner_id))
            if member is not None:
                return member
        except Exception:
            pass

    try:
        for target, overwrite in (channel.overwrites or {}).items():
            if not isinstance(target, discord.Member):
                continue
            if getattr(target, "bot", False):
                continue
            if overwrite.view_channel is True:
                return target
    except Exception:
        pass

    return None


def _ticket_number_for_channel(channel: discord.TextChannel) -> Optional[int]:
    ticket_number = _extract_ticket_number_from_name(channel.name)
    if ticket_number is not None:
        return ticket_number

    ticket_number = _parse_ticket_number_from_topic(channel)
    if ticket_number is not None:
        return ticket_number

    return None


def _is_ticket_channel(channel: discord.TextChannel) -> bool:
    try:
        if int(channel.id) == int(TRANSCRIPTS_CHANNEL_ID or 0):
            return False
    except Exception:
        pass

    name = str(channel.name or "").strip().lower()
    topic = _safe_topic(channel).lower()

    if TICKET_NAME_RE.match(name):
        return True

    if is_public_ticket_topic(topic):
        return True

    if _channel_in_archive_category(channel) and ("owner_id=" in topic or "ticket_number=" in topic):
        return True

    if "owner_id=" in topic and "ticket_number=" in topic:
        return True

    if "owner_id=" in topic and "category=" in topic:
        return True

    if "requester_id=" in topic and "ticket_number=" in topic:
        return True

    return False


def _discover_ticket_categories(guild: discord.Guild) -> List[discord.CategoryChannel]:
    categories: List[discord.CategoryChannel] = []
    seen: Set[int] = set()

    if TICKET_CATEGORY_ID:
        try:
            ch = guild.get_channel(int(TICKET_CATEGORY_ID))
            if isinstance(ch, discord.CategoryChannel):
                categories.append(ch)
                seen.add(int(ch.id))
        except Exception:
            pass

    archive_category = _resolve_archive_category(guild)
    if archive_category is not None and int(archive_category.id) not in seen:
        categories.append(archive_category)
        seen.add(int(archive_category.id))

    try:
        for cat in guild.categories:
            if int(cat.id) in seen:
                continue

            name = str(cat.name or "").lower()
            if (
                "ticket" in name
                or "verify" in name
                or "support" in name
                or "archive" in name
                or "archived" in name
                or "closed" in name
            ):
                categories.append(cat)
                seen.add(int(cat.id))
    except Exception:
        pass

    return categories


def _candidate_ticket_channels(guild: discord.Guild) -> List[discord.TextChannel]:
    categories = _discover_ticket_categories(guild)
    out: List[discord.TextChannel] = []
    seen: Set[int] = set()

    for category in categories:
        try:
            for channel in list(category.text_channels):
                if int(channel.id) in seen:
                    continue
                if int(channel.id) == int(TRANSCRIPTS_CHANNEL_ID or 0):
                    continue
                seen.add(int(channel.id))
                out.append(channel)
        except Exception:
            continue

    try:
        for channel in list(guild.text_channels):
            if int(channel.id) in seen:
                continue
            if int(channel.id) == int(TRANSCRIPTS_CHANNEL_ID or 0):
                continue
            if not _is_ticket_channel(channel):
                continue
            seen.add(int(channel.id))
            out.append(channel)
    except Exception:
        pass

    return out


def _ticket_claimed_by(existing: Optional[Dict[str, Any]]) -> Optional[str]:
    if not isinstance(existing, dict):
        return None
    for key in ("claimed_by", "assigned_to"):
        value = str(existing.get(key) or "").strip()
        if value:
            return value
    return None


def _ticket_transcript_payload(existing: Optional[Dict[str, Any]]) -> Dict[str, Any]:
    if not isinstance(existing, dict):
        return {
            "transcript_url": None,
            "transcript_message_id": None,
            "transcript_channel_id": None,
        }
    return {
        "transcript_url": existing.get("transcript_url"),
        "transcript_message_id": existing.get("transcript_message_id"),
        "transcript_channel_id": existing.get("transcript_channel_id"),
    }


def _merge_authoritative_status(
    *,
    existing: Optional[Dict[str, Any]],
    guessed_status: str,
    guessed_claimed_by: Optional[str],
) -> Dict[str, Any]:
    guessed_status = _normalize_status(guessed_status, OPEN_STATUS)

    if not isinstance(existing, dict):
        status = CLAIMED_STATUS if guessed_claimed_by and guessed_status == OPEN_STATUS else guessed_status
        return {
            "status": status,
            "claimed_by": guessed_claimed_by,
            "assigned_to": guessed_claimed_by,
        }

    existing_status = _normalize_status(existing.get("status"), OPEN_STATUS)
    existing_claimed_by = str(existing.get("claimed_by") or "").strip()
    existing_assigned_to = str(existing.get("assigned_to") or "").strip()
    persistent_assignee = existing_claimed_by or existing_assigned_to

    if existing_status == DELETED_STATUS:
        return {
            "status": DELETED_STATUS,
            "claimed_by": persistent_assignee or guessed_claimed_by,
            "assigned_to": persistent_assignee or guessed_claimed_by,
        }

    if existing_status == CLOSED_STATUS:
        return {
            "status": CLOSED_STATUS,
            "claimed_by": persistent_assignee or guessed_claimed_by,
            "assigned_to": persistent_assignee or guessed_claimed_by,
        }

    if guessed_status == CLOSED_STATUS and existing_status in {OPEN_STATUS, CLAIMED_STATUS}:
        return {
            "status": CLOSED_STATUS,
            "claimed_by": persistent_assignee or guessed_claimed_by,
            "assigned_to": persistent_assignee or guessed_claimed_by,
        }

    if existing_status == CLAIMED_STATUS:
        if persistent_assignee:
            return {
                "status": CLAIMED_STATUS,
                "claimed_by": existing_claimed_by or persistent_assignee,
                "assigned_to": existing_assigned_to or persistent_assignee,
            }
        if guessed_claimed_by:
            return {
                "status": CLAIMED_STATUS,
                "claimed_by": guessed_claimed_by,
                "assigned_to": guessed_claimed_by,
            }
        return {
            "status": OPEN_STATUS,
            "claimed_by": None,
            "assigned_to": None,
        }

    if guessed_claimed_by and guessed_status == OPEN_STATUS:
        return {
            "status": CLAIMED_STATUS,
            "claimed_by": guessed_claimed_by,
            "assigned_to": guessed_claimed_by,
        }

    return {
        "status": guessed_status,
        "claimed_by": guessed_claimed_by,
        "assigned_to": guessed_claimed_by,
    }


def _claimed_display_name(
    *,
    guild: discord.Guild,
    claimed_by: Optional[str],
    existing: Optional[Dict[str, Any]],
) -> Optional[str]:
    claimed_id = str(claimed_by or "").strip()
    if not claimed_id:
        try:
            existing_name = str((existing or {}).get("claimed_by_name") or "").strip()
            if existing_name:
                return existing_name
            existing_assigned_name = str((existing or {}).get("assigned_to_name") or "").strip()
            return existing_assigned_name or None
        except Exception:
            return None

    try:
        member = guild.get_member(int(claimed_id))
        if member is not None:
            return str(member.display_name)
    except Exception:
        pass

    try:
        existing_name = str((existing or {}).get("claimed_by_name") or "").strip()
        if existing_name:
            return existing_name
    except Exception:
        pass

    return None


def _build_core_ticket_payload(
    *,
    guild: discord.Guild,
    channel: discord.TextChannel,
    owner: Optional[discord.Member],
    source: str,
    messages: List[discord.Message],
    existing: Optional[Dict[str, Any]] = None,
) -> Dict[str, Any]:
    existing_dict = existing if isinstance(existing, dict) else {}
    # A safe channel topic does not store category, ghost or sequence metadata.
    category = str(existing_dict.get("category") or "").strip() or _guess_category_from_channel(channel)
    is_ghost = _safe_bool(existing_dict.get("is_ghost"), _guess_is_ghost(channel))
    guessed_status = _guess_status_from_channel(channel)
    ticket_number = _ticket_number_for_channel(channel)
    if ticket_number is None:
        ticket_number = _safe_int(existing_dict.get("ticket_number"), 0) or None
    claimed_by_from_messages = _extract_claimed_staff_id_from_messages(messages)
    initial_message = _extract_initial_message(messages)
    last_activity_at, last_message_id = _extract_last_activity(messages)
    now_iso = _utc_iso(now_utc())

    existing_dict = existing if isinstance(existing, dict) else {}

    owner_id = (
        str(owner.id)
        if owner is not None
        else str(
            _parse_owner_id_from_topic(channel)
            or existing_dict.get("user_id")
            or existing_dict.get("owner_id")
            or existing_dict.get("requester_id")
            or ""
        )
    ).strip()

    username = (
        _safe_str(owner)
        if owner
        else str(existing_dict.get("username") or "").strip()
        or str(existing_dict.get("owner_name") or "").strip()
        or str(existing_dict.get("requester_name") or "").strip()
        or (owner_id or "Unknown User")
    )

    title = (
        _title_for_ticket(owner, category, is_ghost)
        if owner is not None
        else str(existing_dict.get("title") or "").strip()
        or f"{'[GHOST] ' if is_ghost else ''}{category.title()} - {username}"[:180]
    )

    authoritative = _merge_authoritative_status(
        existing=existing,
        guessed_status=guessed_status,
        guessed_claimed_by=claimed_by_from_messages,
    )
    priority = _guess_priority_from_existing(existing)

    claimed_by = authoritative["claimed_by"]
    assigned_to = authoritative["assigned_to"]
    claimed_by_name = _claimed_display_name(
        guild=guild,
        claimed_by=claimed_by,
        existing=existing_dict,
    )
    assigned_to_name = claimed_by_name or str(existing_dict.get("assigned_to_name") or "").strip() or None

    clean_initial_message = initial_message or str(existing_dict.get("initial_message") or "").strip()

    payload: Dict[str, Any] = {
        "guild_id": str(guild.id),
        "user_id": owner_id or "",
        "owner_id": owner_id or "",
        "requester_id": owner_id or "",
        "username": username,
        "owner_name": username,
        "requester_name": username,
        "title": title,
        "category": "ghost" if is_ghost else category,
        "status": authoritative["status"],
        "priority": priority,
        "claimed_by": claimed_by,
        "assigned_to": assigned_to,
        "claimed_by_name": claimed_by_name,
        "assigned_to_name": assigned_to_name,
        "closed_by": None,
        "closed_reason": None,
        "initial_message": clean_initial_message,
        "ai_category_confidence": 0,
        "mod_suggestion": None,
        "mod_suggestion_confidence": 0,
        "updated_at": now_iso,
        "discord_thread_id": str(channel.id),
        "channel_id": str(channel.id),
        "channel_name": channel.name,
        "ticket_number": int(ticket_number) if ticket_number is not None else existing_dict.get("ticket_number"),
        "reopened_at": None,
        "sla_deadline": None,
        "is_ghost": bool(is_ghost),
        "source": source,
        "last_activity_at": last_activity_at,
        "last_message_id": last_message_id,
    }

    return payload


def _build_insert_payload(core: Dict[str, Any]) -> Dict[str, Any]:
    payload = dict(core)
    now_iso = _utc_iso(now_utc())

    payload["created_at"] = now_iso

    status = _normalize_status(payload.get("status"), OPEN_STATUS)

    if status in {OPEN_STATUS, CLAIMED_STATUS}:
        payload["closed_at"] = None
        payload["deleted_at"] = None
        payload["deleted_by"] = None
        payload["deleted_by_name"] = None
    elif status == CLOSED_STATUS:
        payload["closed_at"] = now_iso
        payload["deleted_at"] = None
        payload["deleted_by"] = None
        payload["deleted_by_name"] = None
    elif status == DELETED_STATUS:
        payload["closed_at"] = now_iso
        payload["deleted_at"] = now_iso
        payload["deleted_by"] = None
        payload["deleted_by_name"] = None

    return payload


def _preserve_existing_metadata(existing: Dict[str, Any], payload: Dict[str, Any]) -> None:
    for key in (
        "transcript_url",
        "transcript_message_id",
        "transcript_channel_id",
        "category_id",
        "category_override",
        "category_set_by",
        "category_set_at",
        "matched_category_id",
        "matched_category_name",
        "matched_category_slug",
        "matched_intake_type",
        "matched_category_reason",
        "matched_category_score",
        "decision",
        "source_ticket_id",
        "panel_message_id",
        "webhook_id",
        "webhook_url",
        "transcript_message_url",
    ):
        if existing.get(key) is not None and payload.get(key) in {None, ""}:
            payload[key] = existing.get(key)


def _build_update_payload(existing: Dict[str, Any], core: Dict[str, Any]) -> Dict[str, Any]:
    payload = dict(core)
    now_iso = _utc_iso(now_utc())

    if not str(payload.get("user_id") or "").strip():
        payload["user_id"] = str(existing.get("user_id") or existing.get("owner_id") or existing.get("requester_id") or "")
    if not str(payload.get("owner_id") or "").strip():
        payload["owner_id"] = str(existing.get("owner_id") or existing.get("user_id") or existing.get("requester_id") or "")
    if not str(payload.get("requester_id") or "").strip():
        payload["requester_id"] = str(existing.get("requester_id") or existing.get("user_id") or existing.get("owner_id") or "")

    if not str(payload.get("username") or "").strip():
        payload["username"] = str(existing.get("username") or existing.get("owner_name") or existing.get("requester_name") or "")
    if not str(payload.get("owner_name") or "").strip():
        payload["owner_name"] = str(existing.get("owner_name") or existing.get("username") or existing.get("requester_name") or "")
    if not str(payload.get("requester_name") or "").strip():
        payload["requester_name"] = str(existing.get("requester_name") or existing.get("username") or existing.get("owner_name") or "")

    if not str(payload.get("title") or "").strip():
        payload["title"] = str(existing.get("title") or "")

    if not str(payload.get("initial_message") or "").strip():
        payload["initial_message"] = str(existing.get("initial_message") or "")

    if payload.get("ticket_number") is None:
        payload["ticket_number"] = existing.get("ticket_number")

    payload["priority"] = _normalize_priority(
        existing.get("priority") or payload.get("priority"),
        "medium",
    )

    existing_source = str(existing.get("source") or "").strip()
    if existing_source:
        payload["source"] = existing_source

    if bool(existing.get("category_override")):
        existing_category = str(existing.get("category") or "").strip()
        if existing_category:
            payload["category"] = existing_category

    existing_status = _normalize_status(existing.get("status"), OPEN_STATUS)
    payload_status = _normalize_status(payload.get("status"), OPEN_STATUS)

    existing_claimed_by = str(existing.get("claimed_by") or "").strip()
    existing_assigned_to = str(existing.get("assigned_to") or "").strip()
    existing_claimed_by_name = str(existing.get("claimed_by_name") or "").strip()
    existing_assigned_to_name = str(existing.get("assigned_to_name") or "").strip()

    if not str(payload.get("claimed_by") or "").strip() and existing_claimed_by:
        payload["claimed_by"] = existing_claimed_by

    if not str(payload.get("assigned_to") or "").strip() and existing_assigned_to:
        payload["assigned_to"] = existing_assigned_to or existing_claimed_by

    if not str(payload.get("claimed_by_name") or "").strip() and existing_claimed_by_name:
        payload["claimed_by_name"] = existing_claimed_by_name

    if not str(payload.get("assigned_to_name") or "").strip() and existing_assigned_to_name:
        payload["assigned_to_name"] = existing_assigned_to_name or existing_claimed_by_name

    if existing_status == CLAIMED_STATUS and payload_status == OPEN_STATUS and existing_claimed_by:
        payload["status"] = CLAIMED_STATUS
        payload["claimed_by"] = existing_claimed_by
        payload["assigned_to"] = existing_assigned_to or existing_claimed_by
        if existing_claimed_by_name:
            payload["claimed_by_name"] = existing_claimed_by_name
        if existing_assigned_to_name:
            payload["assigned_to_name"] = existing_assigned_to_name or existing_claimed_by_name

    payload_status = _normalize_status(payload.get("status"), OPEN_STATUS)

    if payload_status in {OPEN_STATUS, CLAIMED_STATUS}:
        if existing_status == CLOSED_STATUS:
            payload["status"] = CLOSED_STATUS
            payload_status = CLOSED_STATUS
        elif existing_status == DELETED_STATUS:
            payload["status"] = DELETED_STATUS
            payload_status = DELETED_STATUS

    if payload_status in {OPEN_STATUS, CLAIMED_STATUS}:
        payload["closed_at"] = None
        payload["closed_by"] = None
        payload["closed_reason"] = None
        payload["closed_by_name"] = None
        payload["deleted_at"] = None
        payload["deleted_by"] = None
        payload["deleted_by_name"] = None
    elif payload_status == CLOSED_STATUS:
        if existing_status != CLOSED_STATUS or not existing.get("closed_at"):
            payload["closed_at"] = now_iso
        else:
            payload["closed_at"] = existing.get("closed_at")
        payload["deleted_at"] = None
        payload["deleted_by"] = None
        payload["deleted_by_name"] = None
        payload["closed_by"] = existing.get("closed_by")
        payload["closed_reason"] = existing.get("closed_reason")
        payload["closed_by_name"] = existing.get("closed_by_name")
    elif payload_status == DELETED_STATUS:
        payload["deleted_at"] = existing.get("deleted_at") or now_iso
        payload["deleted_by"] = existing.get("deleted_by")
        payload["deleted_by_name"] = existing.get("deleted_by_name")
        payload["closed_at"] = existing.get("closed_at") or now_iso
        payload["closed_by"] = existing.get("closed_by")
        payload["closed_by_name"] = existing.get("closed_by_name")
        payload["closed_reason"] = existing.get("closed_reason")

    _preserve_existing_metadata(existing, payload)

    payload["last_activity_at"] = _prefer_newer_iso(
        payload.get("last_activity_at"),
        existing.get("last_activity_at"),
    )
    if not payload.get("last_message_id"):
        payload["last_message_id"] = existing.get("last_message_id")

    return payload


def _normalize_ticket_payload_for_compare(payload: Dict[str, Any]) -> Dict[str, Any]:
    return {
        "guild_id": str(payload.get("guild_id") or ""),
        "user_id": str(payload.get("user_id") or ""),
        "owner_id": str(payload.get("owner_id") or ""),
        "requester_id": str(payload.get("requester_id") or ""),
        "username": str(payload.get("username") or ""),
        "owner_name": str(payload.get("owner_name") or ""),
        "requester_name": str(payload.get("requester_name") or ""),
        "title": str(payload.get("title") or ""),
        "category": str(payload.get("category") or ""),
        "status": str(payload.get("status") or ""),
        "priority": str(payload.get("priority") or ""),
        "claimed_by": str(payload.get("claimed_by") or "") or None,
        "claimed_by_name": str(payload.get("claimed_by_name") or "") or None,
        "assigned_to": str(payload.get("assigned_to") or "") or None,
        "assigned_to_name": str(payload.get("assigned_to_name") or "") or None,
        "closed_by": str(payload.get("closed_by") or "") or None,
        "closed_reason": str(payload.get("closed_reason") or "") or None,
        "initial_message": str(payload.get("initial_message") or ""),
        "discord_thread_id": str(payload.get("discord_thread_id") or ""),
        "channel_id": str(payload.get("channel_id") or ""),
        "channel_name": str(payload.get("channel_name") or ""),
        "ticket_number": payload.get("ticket_number"),
        "is_ghost": bool(payload.get("is_ghost")),
        "source": str(payload.get("source") or ""),
        "last_activity_at": str(payload.get("last_activity_at") or "") or None,
        "last_message_id": str(payload.get("last_message_id") or "") or None,
        "transcript_url": str(payload.get("transcript_url") or "") or None,
        "transcript_message_id": str(payload.get("transcript_message_id") or "") or None,
        "transcript_channel_id": str(payload.get("transcript_channel_id") or "") or None,
        "matched_category_id": str(payload.get("matched_category_id") or "") or None,
        "matched_category_name": str(payload.get("matched_category_name") or "") or None,
        "matched_category_slug": str(payload.get("matched_category_slug") or "") or None,
        "matched_intake_type": str(payload.get("matched_intake_type") or "") or None,
        "matched_category_reason": str(payload.get("matched_category_reason") or "") or None,
        "matched_category_score": payload.get("matched_category_score"),
        "category_override": bool(payload.get("category_override")),
        "category_id": str(payload.get("category_id") or "") or None,
    }


def _existing_row_matches_payload(existing: Dict[str, Any], payload: Dict[str, Any]) -> bool:
    left = _normalize_ticket_payload_for_compare(existing)
    right = _normalize_ticket_payload_for_compare(payload)
    return left == right


async def _sync_channel_internal(
    *,
    channel: discord.TextChannel,
    source: str,
    dry_run: bool,
) -> Dict[str, Any]:
    guild = channel.guild
    existing = await get_ticket_by_any_channel_id(channel.id)
    if is_public_ticket_topic(_safe_topic(channel)) and not isinstance(existing, dict):
        # Creation may still be persisting its ticket row. Without the old
        # owner_id= topic, a staff overwrite cannot prove who requested it.
        # Never invent a requester or insert a conflicting recovery row.
        return {
            "channel_id": str(channel.id),
            "channel_name": channel.name,
            "action": "skipped",
            "reason": "public_topic_has_no_authoritative_ticket_row",
        }
    owner = _extract_owner_member(guild, channel, existing=existing)
    messages = await _fetch_recent_messages(channel, limit=50)

    core_payload = _build_core_ticket_payload(
        guild=guild,
        channel=channel,
        owner=owner,
        source=source,
        messages=messages,
        existing=existing,
    )

    row_summary: Dict[str, Any] = {
        "channel_id": str(channel.id),
        "channel_name": channel.name,
        "status": core_payload.get("status"),
        "user_id": core_payload.get("user_id"),
        "ticket_number": core_payload.get("ticket_number"),
        "lifecycle_location": _channel_lifecycle_location(channel),
        "action": "unchanged",
    }

    if dry_run:
        row_summary["action"] = "would_update" if existing else "would_insert"
        return row_summary

    if existing:
        update_payload = _build_update_payload(existing, core_payload)

        if _existing_row_matches_payload(existing, update_payload):
            try:
                await safe_optional_update_by_channel_id(
                    channel.id,
                    {
                        "channel_name": channel.name,
                        "last_activity_at": _prefer_newer_iso(
                            core_payload.get("last_activity_at"),
                            existing.get("last_activity_at"),
                        ),
                        "last_message_id": core_payload.get("last_message_id") or existing.get("last_message_id"),
                    },
                )
            except Exception:
                pass

            row_summary["action"] = "unchanged"
            return row_summary

        updated_row = await update_ticket_by_channel_id(
            channel.id,
            update_payload,
            allow_thread_fallback=True,
        )
        if updated_row is not None:
            try:
                await safe_optional_update_by_channel_id(
                    channel.id,
                    {
                        "channel_name": channel.name,
                        "is_ghost": core_payload.get("is_ghost"),
                        "ticket_number": core_payload.get("ticket_number"),
                        "user_id": core_payload.get("user_id"),
                        "owner_id": core_payload.get("owner_id"),
                        "requester_id": core_payload.get("requester_id"),
                        "username": core_payload.get("username"),
                        "owner_name": core_payload.get("owner_name"),
                        "requester_name": core_payload.get("requester_name"),
                        "claimed_by": update_payload.get("claimed_by"),
                        "claimed_by_name": update_payload.get("claimed_by_name"),
                        "assigned_to": update_payload.get("assigned_to"),
                        "assigned_to_name": update_payload.get("assigned_to_name"),
                        "last_activity_at": update_payload.get("last_activity_at"),
                        "last_message_id": update_payload.get("last_message_id"),
                    },
                )
            except Exception:
                pass

            row_summary["action"] = "updated"
            row_summary["status"] = update_payload.get("status")
            return row_summary

        row_summary["action"] = "error"
        row_summary["error"] = "update_failed"
        return row_summary

    insert_payload = _build_insert_payload(core_payload)
    inserted_row = await insert_ticket(insert_payload)
    if inserted_row is not None:
        try:
            await safe_optional_update_by_channel_id(
                channel.id,
                {
                    "channel_name": channel.name,
                    "is_ghost": core_payload.get("is_ghost"),
                    "ticket_number": core_payload.get("ticket_number"),
                    "user_id": core_payload.get("user_id"),
                    "owner_id": core_payload.get("owner_id"),
                    "requester_id": core_payload.get("requester_id"),
                    "username": core_payload.get("username"),
                    "owner_name": core_payload.get("owner_name"),
                    "requester_name": core_payload.get("requester_name"),
                    "claimed_by": core_payload.get("claimed_by"),
                    "claimed_by_name": core_payload.get("claimed_by_name"),
                    "assigned_to": core_payload.get("assigned_to"),
                    "assigned_to_name": core_payload.get("assigned_to_name"),
                    "last_activity_at": core_payload.get("last_activity_at"),
                    "last_message_id": core_payload.get("last_message_id"),
                },
            )
        except Exception:
            pass

        row_summary["action"] = "inserted"
        return row_summary

    row_summary["action"] = "error"
    row_summary["error"] = "insert_failed"
    return row_summary


async def sync_active_ticket_channels_for_guild(
    guild: discord.Guild,
    *,
    source: str = "discord_sync",
    include_closed_visible_channels: bool = True,
    dry_run: bool = False,
) -> Dict[str, Any]:
    categories = _discover_ticket_categories(guild)
    channels = _candidate_ticket_channels(guild)

    summary: Dict[str, Any] = {
        "guild_id": str(guild.id),
        "categories_scanned": len(categories),
        "channels_scanned": 0,
        "matched_ticket_channels": 0,
        "inserted": 0,
        "updated": 0,
        "unchanged": 0,
        "skipped": 0,
        "errors": 0,
        "rows": [],
        "dry_run": bool(dry_run),
    }

    seen: Set[int] = set()

    for channel in channels:
        if int(channel.id) in seen:
            continue
        seen.add(int(channel.id))

        summary["channels_scanned"] += 1

        if not _is_ticket_channel(channel):
            summary["skipped"] += 1
            summary["rows"].append(
                {
                    "channel_id": str(channel.id),
                    "channel_name": channel.name,
                    "lifecycle_location": _channel_lifecycle_location(channel),
                    "action": "skipped",
                    "reason": "not_ticket_channel",
                }
            )
            continue

        status = _guess_status_from_channel(channel)
        if status == CLOSED_STATUS and not include_closed_visible_channels:
            summary["skipped"] += 1
            summary["rows"].append(
                {
                    "channel_id": str(channel.id),
                    "channel_name": channel.name,
                    "lifecycle_location": _channel_lifecycle_location(channel),
                    "action": "skipped",
                    "reason": "closed_filtered_out",
                }
            )
            continue

        summary["matched_ticket_channels"] += 1

        try:
            row_summary = await _sync_channel_internal(
                channel=channel,
                source=source,
                dry_run=dry_run,
            )
            action = str(row_summary.get("action") or "unknown")

            if action == "inserted":
                summary["inserted"] += 1
            elif action == "updated":
                summary["updated"] += 1
            elif action == "unchanged":
                summary["unchanged"] += 1
            elif action == "skipped":
                summary["skipped"] += 1
            elif action == "error":
                summary["errors"] += 1

            summary["rows"].append(row_summary)
        except Exception as e:
            summary["errors"] += 1
            summary["rows"].append(
                {
                    "channel_id": str(channel.id),
                    "channel_name": channel.name,
                    "lifecycle_location": _channel_lifecycle_location(channel),
                    "action": "error",
                    "error": repr(e),
                }
            )

    return summary


async def sync_one_ticket_channel(
    channel: discord.TextChannel,
    *,
    source: str = "discord_sync_one",
    dry_run: bool = False,
) -> Dict[str, Any]:
    guild = channel.guild

    if not _is_ticket_channel(channel):
        return {
            "guild_id": str(guild.id),
            "categories_scanned": 0,
            "channels_scanned": 1,
            "matched_ticket_channels": 0,
            "inserted": 0,
            "updated": 0,
            "unchanged": 0,
            "skipped": 1,
            "errors": 0,
            "rows": [
                {
                    "channel_id": str(channel.id),
                    "channel_name": channel.name,
                    "lifecycle_location": _channel_lifecycle_location(channel),
                    "action": "skipped",
                    "reason": "not_ticket_channel",
                }
            ],
            "dry_run": bool(dry_run),
        }

    try:
        row_summary = await _sync_channel_internal(
            channel=channel,
            source=source,
            dry_run=dry_run,
        )

        result: Dict[str, Any] = {
            "guild_id": str(guild.id),
            "categories_scanned": 0,
            "channels_scanned": 1,
            "matched_ticket_channels": 1,
            "inserted": 0,
            "updated": 0,
            "unchanged": 0,
            "skipped": 0,
            "errors": 0,
            "rows": [row_summary],
            "dry_run": bool(dry_run),
        }

        action = str(row_summary.get("action") or "unknown")
        if action == "inserted":
            result["inserted"] = 1
        elif action == "updated":
            result["updated"] = 1
        elif action == "unchanged":
            result["unchanged"] = 1
        elif action == "skipped":
            result["skipped"] = 1
        elif action == "error":
            result["errors"] = 1

        return result

    except Exception as e:
        return {
            "guild_id": str(guild.id),
            "categories_scanned": 0,
            "channels_scanned": 1,
            "matched_ticket_channels": 1,
            "inserted": 0,
            "updated": 0,
            "unchanged": 0,
            "skipped": 0,
            "errors": 1,
            "rows": [
                {
                    "channel_id": str(channel.id),
                    "channel_name": channel.name,
                    "lifecycle_location": _channel_lifecycle_location(channel),
                    "action": "error",
                    "error": repr(e),
                }
            ],
            "dry_run": bool(dry_run),
        }


__all__ = [
    "OPEN_STATUS",
    "CLAIMED_STATUS",
    "CLOSED_STATUS",
    "DELETED_STATUS",
    "sync_active_ticket_channels_for_guild",
    "sync_one_ticket_channel",
]
