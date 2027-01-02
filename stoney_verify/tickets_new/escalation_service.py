# stoney_verify/tickets_new/escalation_service.py
from __future__ import annotations

"""Panel/category escalation for tickets (Slice 2 continuation).

Staff transfer changes *who* owns a ticket. Escalation changes *which
queue* owns it: the ticket's category is moved to another of the
guild's configured ticket categories (the same categories panels offer
when a ticket is opened).

What an escalation does, in order:

1. Loads the ticket row and rejects missing / closed / deleted rows.
2. Resolves the target category from the guild's own configured
   categories (``intake_service.get_category_by_slug``) — an unknown
   slug is rejected, never invented.
3. Writes the new category through
   ``repository.escalate_ticket_category`` as an explicit staff
   override, so sync/AI-matching passes keep the staff decision.
4. Moves the Discord channel when the target category carries its own
   Discord category channel. Category rows may name one through the
   ``discord_category_id`` / ``channel_category_id`` raw fields; most
   guilds run every open ticket under the single configured open-ticket
   category, in which case there is nowhere distinct to move and the
   channel stays put (reported honestly in the result).
5. Logs a ``ticket_escalated`` activity event and posts a short notice
   in the ticket channel. Both are best-effort: a failed notice never
   undoes a completed escalation.
"""

from typing import Any, Dict, Optional

import discord

from . import repository as repo
from .event_service import log_ticket_escalated
from .intake_service import get_category_by_slug


def _slug(value: Any) -> str:
    return str(value or "").strip().lower().replace(" ", "_").replace("-", "_")


def _current_category_slug(row: Dict[str, Any]) -> str:
    return _slug(row.get("matched_category_slug") or row.get("category"))


def target_discord_category_id(category_row: Dict[str, Any]) -> int:
    """A category row may carry its own Discord category channel id in
    its raw storage fields; 0 means 'no distinct channel category'."""
    raw = category_row.get("raw") if isinstance(category_row.get("raw"), dict) else {}
    for source in (category_row, raw):
        for key in ("discord_category_id", "channel_category_id", "discord_category"):
            try:
                value = int(str(source.get(key) or "0") or 0)
            except (TypeError, ValueError):
                value = 0
            if value > 0:
                return value
    return 0


async def escalate_ticket(
    *,
    channel: discord.TextChannel,
    target_category_slug: str,
    actor_id: Optional[int | str] = None,
    actor_name: Optional[str] = None,
) -> Dict[str, Any]:
    """Escalate the ticket living in ``channel`` to another category."""
    guild = channel.guild
    guild_id = int(guild.id)
    channel_id = int(channel.id)

    target_slug = _slug(target_category_slug)
    if not target_slug:
        return {"status": "invalid", "error": "A target category is required."}

    row = await repo.get_ticket_by_any_channel_id(channel_id)
    if not row:
        return {"status": "not_found", "error": "That channel is not a known ticket."}
    status = str(row.get("status") or "").strip().lower()
    if status in {"closed", "deleted"}:
        return {"status": "invalid", "error": f"A {status} ticket cannot be escalated."}

    from_slug = _current_category_slug(row)
    if from_slug == target_slug:
        return {
            "status": "already_there",
            "channel_id": str(channel_id),
            "from_category": from_slug,
            "to_category": target_slug,
        }

    target = await get_category_by_slug(guild_id=guild_id, slug=target_slug)
    if target is None:
        return {
            "status": "invalid",
            "error": f"Category '{target_slug}' is not one of this server's ticket categories.",
        }
    target_name = str(target.get("name") or target_slug)

    updated = await repo.escalate_ticket_category(
        channel_id=channel_id,
        category_slug=target_slug,
        category_id=target.get("id"),
        category_name=target_name,
        intake_type=target.get("intake_type"),
        actor_id=actor_id,
        actor_name=actor_name,
    )
    if updated is None:
        return {"status": "failed", "error": "The ticket changed while escalating; nothing was written."}

    # Channel move — only when the target category names its own
    # Discord category channel and the ticket is not already under it.
    moved = False
    discord_category_id = target_discord_category_id(target)
    if discord_category_id > 0:
        current_parent = getattr(channel, "category", None)
        current_parent_id = int(getattr(current_parent, "id", 0) or 0)
        if current_parent_id != discord_category_id:
            target_parent = guild.get_channel(discord_category_id)
            if isinstance(target_parent, discord.CategoryChannel):
                try:
                    await channel.edit(
                        category=target_parent,
                        reason=f"Ticket escalated to {target_name} by {actor_name or actor_id or 'staff'}",
                    )
                    moved = True
                except Exception as exc:
                    print(f"⚠️ escalation channel move failed channel={channel_id}: {repr(exc)}")

    try:
        await log_ticket_escalated(
            guild_id=guild_id,
            actor_user_id=actor_id,
            actor_name=actor_name,
            channel_id=channel_id,
            from_category=from_slug,
            to_category=target_slug,
            to_category_name=target_name,
            reason=f"Escalated from {from_slug or 'uncategorized'} to {target_name}",
            ticket_row=updated,
        )
    except Exception as exc:
        print(f"⚠️ escalation event log failed channel={channel_id}: {repr(exc)}")

    try:
        await channel.send(
            f"📂 This ticket was escalated to **{target_name}**"
            + (f" by {actor_name}" if actor_name else "")
            + "."
        )
    except Exception:
        pass

    return {
        "status": "ok",
        "channel_id": str(channel_id),
        "from_category": from_slug,
        "to_category": target_slug,
        "to_category_name": target_name,
        "channel_moved": moved,
    }


__all__ = [
    "escalate_ticket",
    "target_discord_category_id",
]
