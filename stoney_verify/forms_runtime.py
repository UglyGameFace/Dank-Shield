from __future__ import annotations

"""Forms runtime (second-wave Slice 5): submission routing and the
ban-appeal unban action.

The pure decisions (who may submit, answer validation, decisions)
live in :mod:`stoney_verify.forms_service`; the dashboard queue
handlers live in :mod:`stoney_verify.forms_dashboard`. This module
is the Discord side:

- ``submit_submission`` stores a member's answers, then routes them
  where the form says: an embed in the form's staff channel and/or a
  ticket opened through the ticket service's own
  ``create_ticket_channel`` with the answers as the opening message.
  Routing is best-effort AFTER the save — a submission is never lost
  because a channel post or a ticket failed; the result says what
  actually happened.
- ``attempt_ban_appeal_unban`` is the ONLY action a form decision
  can take, and it takes it through the existing moderation path:
  the member browser's own ``unban_blockers`` guard, ``action_lock``
  and ``record_member_action`` (imported, not re-implemented), then
  ``guild.unban``. Blockers are reported, never bypassed.
"""

from datetime import datetime, timezone
from typing import Any

import discord

from .forms_service import (
    SETTINGS_KEY,
    Submission,
    add_submission,
    format_answers_lines,
    get_form,
    make_submission_id,
    normalize_answers,
    settings_from_config,
    settings_payload,
    submission_blocker,
    submission_payload,
    with_submission_ticket,
)
from .guild_config import get_guild_config, upsert_guild_config


async def _load(guild_id: int):
    return settings_from_config(await get_guild_config(int(guild_id)))


async def _save(guild_id: int, settings) -> None:
    await upsert_guild_config(int(guild_id), {SETTINGS_KEY: settings_payload(settings)})


def build_submission_embed(guild: Any, form: Any, sub: Submission) -> discord.Embed:
    embed = discord.Embed(
        title=f"📋 {form.title} — new submission",
        description=(
            f"From **{sub.user_name}** (<@{sub.user_id}>)\n"
            + "\n".join(format_answers_lines(sub))
        )[:4000],
        color=discord.Color.blurple(),
    )
    embed.set_footer(
        text=f"Submission {sub.id} — decide it in Forms (Home → Forms → Submissions)."
    )
    return embed


async def submit_submission(
    guild: Any,
    member: Any,
    form_id: str,
    raw_answers: Any,
    *,
    now: datetime | None = None,
) -> dict[str, Any]:
    guild_id = int(guild.id)
    settings = await _load(guild_id)
    if not settings.enabled:
        return {"status": "error", "error": "Forms are turned off in this server."}
    form = get_form(settings, str(form_id or ""))
    if form is None or not form.enabled:
        return {"status": "error", "error": "That form isn't available anymore."}
    stamp = (now or datetime.now(timezone.utc)).astimezone(timezone.utc)
    blocker = submission_blocker(settings, form, getattr(member, "id", ""), stamp)
    if blocker:
        return {"status": "error", "error": blocker}
    answers, error = normalize_answers(form, raw_answers)
    if error:
        return {"status": "error", "error": error}
    sub = Submission(
        id=make_submission_id(),
        form_id=form.id,
        form_title=form.title,
        user_id=str(getattr(member, "id", "") or ""),
        user_name=str(getattr(member, "display_name", None) or getattr(member, "name", "") or "")[:120],
        answers=tuple(answers),
        status="pending",
        created_at=stamp.isoformat(),
    )
    updated, add_error = add_submission(settings, sub)
    if add_error == "full":
        return {
            "status": "error",
            "error": "The submissions queue is full of undecided submissions. Staff need to decide some before new ones can be sent.",
        }
    await _save(guild_id, updated)
    verified = await _load(guild_id)
    if not any(existing.id == sub.id for existing in verified.submissions):
        return {"status": "error", "error": "That submission didn't save when I read it back — nothing was sent."}

    routed: dict[str, Any] = {"staff_channel": False, "ticket_channel_id": 0}
    if form.staff_channel_id:
        channel = guild.get_channel(int(form.staff_channel_id)) if hasattr(guild, "get_channel") else None
        if channel is not None:
            try:
                await channel.send(
                    embed=build_submission_embed(guild, form, sub),
                    allowed_mentions=discord.AllowedMentions.none(),
                )
                routed["staff_channel"] = True
            except Exception:
                routed["staff_channel"] = False
    if form.open_ticket:
        try:
            from .tickets_new.service import create_ticket_channel

            opening = (
                f"Form submission — {form.title}\n"
                + "\n".join(format_answers_lines(sub))
            )
            channel = await create_ticket_channel(
                guild=guild,
                owner=member,
                category=form.ticket_category,
                source="form_submission",
                opening_message=opening[:1900],
            )
            channel_id = int(getattr(channel, "id", 0) or 0)
            if channel_id:
                routed["ticket_channel_id"] = channel_id
                current = await _load(guild_id)
                await _save(guild_id, with_submission_ticket(current, sub.id, channel_id))
        except Exception:
            routed["ticket_channel_id"] = 0
    return {"status": "ok", "submission": submission_payload(sub), "routed": routed}


async def attempt_ban_appeal_unban(guild: Any, actor: Any, sub: Submission) -> str:
    """Lift a ban for an approved ban appeal, through the existing
    moderation path only. Returns a plain result line; "" is never
    returned — every outcome is stated, including blockers."""
    from .commands_ext.member_role_browser_common import (
        action_lock,
        record_member_action,
        unban_blockers,
    )

    target_id = int(sub.user_id or 0)
    if not target_id:
        return "No unban was attempted: the submission has no user ID."
    blockers = unban_blockers(guild, actor, target_id)
    if blockers:
        return "Unban blocked: " + "; ".join(blockers)
    audit_reason = (
        f"Ban appeal approved via Dank Shield forms by {actor} ({getattr(actor, 'id', '')})"
    )
    async with action_lock(int(guild.id), target_id, "unban"):
        try:
            ban_entry = await guild.fetch_ban(discord.Object(id=target_id))
        except discord.NotFound:
            ban_entry = None
        except discord.Forbidden:
            return "Unban blocked: Dank Shield could not check the ban list (it needs Ban Members)."
        except Exception as exc:
            return f"Unban failed: {type(exc).__name__}. Nothing changed."
        if ban_entry is None:
            await record_member_action(
                guild_id=int(guild.id),
                actor_id=int(getattr(actor, "id", 0) or 0),
                target_id=target_id,
                action="unban",
                reason="Ban appeal approved, but the user was not banned; nothing to unban.",
                metadata={"ok": True, "changed": False, "source": "form_ban_appeal", "submission_id": sub.id},
            )
            return "That user is not currently banned — nothing to unban."
        banned_user = getattr(ban_entry, "user", None) or discord.Object(id=target_id)
        try:
            await guild.unban(banned_user, reason=audit_reason)
            result = "Ban lifted through the normal unban path."
            ok, changed = True, True
        except discord.NotFound:
            result = "That user is not currently banned — nothing to unban."
            ok, changed = True, False
        except discord.Forbidden:
            result = "Discord blocked the unban. Check Ban Members and role hierarchy."
            ok, changed = False, False
        except Exception as exc:
            result = f"Unban failed: {type(exc).__name__}."
            ok, changed = False, False
        await record_member_action(
            guild_id=int(guild.id),
            actor_id=int(getattr(actor, "id", 0) or 0),
            target_id=target_id,
            action="unban",
            reason=f"Ban appeal {sub.id}: {result}",
            metadata={"ok": ok, "changed": changed, "source": "form_ban_appeal", "submission_id": sub.id},
        )
        return result


__all__ = [
    "attempt_ban_appeal_unban",
    "build_submission_embed",
    "submit_submission",
]
